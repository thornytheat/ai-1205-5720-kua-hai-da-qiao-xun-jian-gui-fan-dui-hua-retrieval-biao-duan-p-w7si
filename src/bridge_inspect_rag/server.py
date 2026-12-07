"""Standard-library ThreadingHTTPServer JSON API for bridge inspection RAG."""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from bridge_inspect_rag.core import (
    BridgeRagError,
    ReceiptNotFoundError,
    RepealOrderConflictError,
    RepealOrderNotFoundError,
    StaleVersionError,
)
from bridge_inspect_rag.pipeline import BridgeInspectionPipeline

REGISTERED_ROUTES: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL epoch check"},
    {"method": "GET", "path": "/routes", "summary": "List registered JSON endpoints"},
    {"method": "GET", "path": "/api/v1/bridge/state", "summary": "Inspect manual/ACL epoch versions and cache stats"},
    {"method": "GET", "path": "/api/v1/bridge/receipts", "summary": "List recent disposition audit receipts (supports ?needs_review=true)"},
    {"method": "GET", "path": "/api/v1/bridge/receipts/{receipt_id}", "summary": "Fetch one original issuance receipt / work-order record"},
    {"method": "GET", "path": "/api/v1/bridge/receipts/{receipt_id}/evidence", "summary": "Verify receipt epoch version matches cited evidence and reproduce the then-judgment"},
    {"method": "GET", "path": "/api/v1/bridge/reconcile", "summary": "Reconcile receipt digests, anti-leak invariants, and repeal review queue"},
    {"method": "GET", "path": "/api/v1/bridge/review-queue", "summary": "Adjudicated list of prior work orders needing re-review after repeal backfill"},
    {"method": "GET", "path": "/api/v1/bridge/repeal-orders", "summary": "List recorded repeal orders (废止单) with status"},
    {"method": "GET", "path": "/api/v1/bridge/repeal-orders/{order_id}", "summary": "Fetch one repeal order document and lifecycle state"},
    {"method": "POST", "path": "/api/v1/bridge/ask", "summary": "Run multi-turn inspection RAG and issue disposition work-order"},
    {"method": "POST", "path": "/api/v1/bridge/ledger/publish", "summary": "Publish manual clauses with optimistic version lock"},
    {"method": "POST", "path": "/api/v1/bridge/ledger/revoke", "summary": "Revoke/abolish a manual clause and invalidate caches"},
    {"method": "POST", "path": "/api/v1/bridge/ledger/repeal", "summary": "Back-fill a repeal order (idempotent by order_id; back-dated invalidation)"},
    {"method": "POST", "path": "/api/v1/bridge/ledger/repeal/withdraw", "summary": "Withdraw a repeal order and recompute the review queue"},
    {"method": "POST", "path": "/api/v1/bridge/acl/update", "summary": "Update bridge-section ACL rules and invalidate caches"},
]

# Path spellings accepted as aliases for the canonical repeal/review routes.
_PATH_ALIASES: dict[str, str] = {
    # Repeal order submission (POST collection / singular document spellings).
    "/api/v1/bridge/ledger/repeals": "/api/v1/bridge/ledger/repeal",
    "/api/v1/bridge/ledger/repeal-order": "/api/v1/bridge/ledger/repeal",
    "/api/v1/bridge/ledger/repeal-orders": "/api/v1/bridge/ledger/repeal",
    "/api/v1/bridge/ledger/abolition": "/api/v1/bridge/ledger/repeal",
    "/api/v1/bridge/ledger/abolish": "/api/v1/bridge/ledger/repeal",
    "/api/v1/bridge/ledger/abolition-order": "/api/v1/bridge/ledger/repeal",
    "/api/v1/bridge/ledger/abolition-orders": "/api/v1/bridge/ledger/repeal",
    # Repeal order withdrawal.
    "/api/v1/bridge/ledger/repeal/withdraw": "/api/v1/bridge/ledger/repeal/withdraw",
    "/api/v1/bridge/ledger/repeals/withdraw": "/api/v1/bridge/ledger/repeal/withdraw",
    "/api/v1/bridge/ledger/repeal-order/withdraw": "/api/v1/bridge/ledger/repeal/withdraw",
    "/api/v1/bridge/ledger/repeal-orders/withdraw": "/api/v1/bridge/ledger/repeal/withdraw",
    "/api/v1/bridge/ledger/abolition/withdraw": "/api/v1/bridge/ledger/repeal/withdraw",
    "/api/v1/bridge/ledger/abolish/withdraw": "/api/v1/bridge/ledger/repeal/withdraw",
    "/api/v1/bridge/ledger/abolition-order/withdraw": "/api/v1/bridge/ledger/repeal/withdraw",
    # Repeal order listing/detail.
    "/api/v1/bridge/repeals": "/api/v1/bridge/repeal-orders",
    "/api/v1/bridge/repeal-order": "/api/v1/bridge/repeal-orders",
    "/api/v1/bridge/abolition-orders": "/api/v1/bridge/repeal-orders",
    "/api/v1/bridge/abolitions": "/api/v1/bridge/repeal-orders",
    # Review queue spellings.
    "/api/v1/bridge/review_queue": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/review-list": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/reviews": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/review/list": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/ledger/review-queue": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/ledger/review": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/ledger/review-list": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/work-orders": "/api/v1/bridge/review-queue",
    "/api/v1/bridge/prior-work-orders-review": "/api/v1/bridge/review-queue",
}


class BridgeRagHttpApp:
    """Pure in-process HTTP router usable directly in unit tests or via ThreadingHTTPServer."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_path: str | Path | None = None,
        data_dir: str | Path | None = None,
    ) -> None:
        self.pipeline = BridgeInspectionPipeline(
            db_path=db_path,
            config_path=config_path,
            data_dir=data_dir,
        )

    @staticmethod
    def _query_value(query: dict[str, list[str]], key: str, default: str | None = None) -> str | None:
        values = query.get(key)
        if not values:
            return default
        return values[0]

    @staticmethod
    def _truthy(value: str | None) -> bool:
        return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

    def dispatch(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        parsed_url = urlparse(path)
        clean_path = parsed_url.path.rstrip("/") or "/"
        query = parse_qs(parsed_url.query, keep_blank_values=True)
        clean_path = _PATH_ALIASES.get(clean_path, clean_path)
        verb = method.upper()
        body = payload or {}

        try:
            if verb == "GET" and clean_path == "/healthz":
                snap = self.pipeline.ledger.snapshot_state()
                return HTTPStatus.OK, {
                    "status": "ok",
                    "manual_version": snap.manual_version,
                    "acl_version": snap.acl_version,
                    "clause_count": snap.clause_count,
                }
            if verb == "GET" and clean_path == "/routes":
                return HTTPStatus.OK, {"routes": REGISTERED_ROUTES}
            if verb == "GET" and clean_path == "/api/v1/bridge/state":
                return HTTPStatus.OK, {
                    "state": self.pipeline.ledger.snapshot_state().to_dict(),
                    "caches": {
                        "acl": self.pipeline.acl.cache_stats(),
                        "pruner": self.pipeline.pruner.cache_stats(),
                        "retriever": self.pipeline.retriever.cache_stats(),
                    },
                }
            if verb == "GET" and clean_path == "/api/v1/bridge/receipts":
                limit = int(self._query_value(query, "limit", "20") or 20)
                receipts = self.pipeline.receipts.list_recent_receipts(limit=max(1, min(limit, 500)))
                if self._truthy(self._query_value(query, "needs_review")) or self._truthy(
                    self._query_value(query, "review")
                ):
                    queue = self.pipeline.review_queue(limit=max(limit, 200))
                    flagged_by_receipt = {item.receipt_id: item.to_dict() for item in queue.items}
                    annotated = []
                    for receipt in receipts:
                        item = flagged_by_receipt.get(str(receipt.get("receipt_id", "")))
                        if item is not None:
                            annotated.append({**receipt, "needs_review": True, "review": item})
                    return HTTPStatus.OK, {
                        "receipts": annotated,
                        "review_queue": queue.to_dict(),
                        "review_required_count": queue.review_required_count,
                    }
                clause_filter = self._query_value(query, "clause_id")
                if clause_filter:
                    receipts = [
                        r
                        for r in receipts
                        if clause_filter
                        in [c.get("clause_id") for c in (r.get("work_order") or {}).get("grounded_citations", [])]
                    ]
                return HTTPStatus.OK, {"receipts": receipts}

            if verb == "GET" and clean_path.startswith("/api/v1/bridge/receipts/") and (
                clean_path.endswith("/evidence") or clean_path.endswith("/verify") or clean_path.endswith("/reproduce")
            ):
                parts = clean_path.strip("/").split("/")
                # ['api', 'v1', 'bridge', 'receipts', '{receipt_id}', 'evidence']
                receipt_id = parts[4] if len(parts) >= 6 else ""
                receipt = self.pipeline.get_receipt(receipt_id)
                if receipt is None:
                    raise ReceiptNotFoundError(receipt_id)
                return HTTPStatus.OK, {
                    "receipt_id": receipt_id,
                    "evidence": self.pipeline.verify_receipt_evidence(receipt),
                    "reproduction": self.pipeline.reproduce_receipt_judgment(receipt),
                }

            if verb == "GET" and clean_path.startswith("/api/v1/bridge/receipts/"):
                receipt_id = clean_path.rsplit("/", 1)[-1]
                receipt = self.pipeline.get_receipt(receipt_id)
                if receipt is None:
                    raise ReceiptNotFoundError(receipt_id)
                return HTTPStatus.OK, {"receipt": receipt}

            if verb == "GET" and clean_path == "/api/v1/bridge/reconcile":
                report = self.pipeline.receipts.reconcile_receipts(
                    limit=int(self._query_value(query, "limit", "100") or 100)
                ).to_dict()
                return HTTPStatus.OK, report

            if verb == "GET" and clean_path == "/api/v1/bridge/review-queue":
                queue = self.pipeline.review_queue(
                    include_subsequent=self._truthy(self._query_value(query, "include_subsequent")),
                    limit=int(self._query_value(query, "limit", "200") or 200),
                )
                return HTTPStatus.OK, queue.to_dict()

            if verb == "GET" and clean_path == "/api/v1/bridge/repeal-orders":
                status_filter = self._query_value(query, "status")
                if status_filter is not None and not status_filter.strip():
                    status_filter = None
                orders = self.pipeline.list_repeal_orders(status=status_filter)
                return HTTPStatus.OK, {
                    "repeal_orders": [o.to_dict() for o in orders],
                    "count": len(orders),
                }

            if verb == "GET" and (
                clean_path.startswith("/api/v1/bridge/repeal-orders/")
                or clean_path.startswith("/api/v1/bridge/repeals/")
                or clean_path.startswith("/api/v1/bridge/abolition-orders/")
                or clean_path.startswith("/api/v1/bridge/abolitions/")
            ):
                order_id = clean_path.rsplit("/", 1)[-1]
                order = self.pipeline.get_repeal_order(order_id)
                if order is None:
                    raise RepealOrderNotFoundError(order_id)
                return HTTPStatus.OK, {"repeal_order": order.to_dict()}

            if verb == "POST" and clean_path == "/api/v1/bridge/ask":
                turns = body.get("turns")
                engineer = body.get("engineer")
                as_of_iso = body.get("as_of_iso")
                if not turns or not engineer or not as_of_iso:
                    return HTTPStatus.BAD_REQUEST, {
                        "error": "INVALID_REQUEST",
                        "message": "Fields 'turns', 'engineer', and 'as_of_iso' are required.",
                    }
                receipt = self.pipeline.ask_inspection(
                    turns=turns,
                    engineer=engineer,
                    as_of_iso=str(as_of_iso),
                    trace_id=body.get("trace_id"),
                )
                return HTTPStatus.OK, receipt.to_dict()

            if verb == "POST" and clean_path == "/api/v1/bridge/ledger/publish":
                if "expected_version" not in body or "clauses" not in body:
                    return HTTPStatus.BAD_REQUEST, {
                        "error": "INVALID_REQUEST",
                        "message": "Fields 'expected_version' and 'clauses' are required.",
                    }
                mut = self.pipeline.publish_clauses(
                    expected_version=int(body["expected_version"]),
                    clauses=list(body["clauses"]),
                    actor=str(body.get("actor", "api_editor")),
                    reason=str(body.get("reason", "api_publish")),
                )
                return HTTPStatus.OK, mut.to_dict()

            if verb == "POST" and clean_path == "/api/v1/bridge/ledger/revoke":
                if "expected_version" not in body or "clause_id" not in body or "effective_to" not in body:
                    return HTTPStatus.BAD_REQUEST, {
                        "error": "INVALID_REQUEST",
                        "message": "Fields 'expected_version', 'clause_id', and 'effective_to' are required.",
                    }
                mut = self.pipeline.revoke_clause(
                    expected_version=int(body["expected_version"]),
                    clause_id=str(body["clause_id"]),
                    effective_to=str(body["effective_to"]),
                    actor=str(body.get("actor", "api_safety_director")),
                    reason=str(body.get("reason", "api_revoke")),
                )
                return HTTPStatus.OK, mut.to_dict()

            if verb == "POST" and clean_path == "/api/v1/bridge/ledger/repeal":
                order_payload = self._extract_repeal_payload(body)
                if order_payload.get("_error"):
                    return HTTPStatus.BAD_REQUEST, order_payload["_error"]
                expected_version = body.get("expected_version")
                mut = self.pipeline.record_repeal_order(
                    order_payload,
                    expected_version=int(expected_version) if expected_version is not None else None,
                )
                return HTTPStatus.OK, mut.to_dict()

            if verb == "POST" and clean_path == "/api/v1/bridge/ledger/repeal/withdraw":
                order_id = (
                    body.get("order_id")
                    or body.get("repeal_id")
                    or body.get("repeal_order_id")
                    or body.get("abolition_order_id")
                    or body.get("abolition_id")
                    or body.get("order_no")
                    or body.get("bill_id")
                    or body.get("doc_no")
                    or body.get("id")
                )
                if not order_id:
                    return HTTPStatus.BAD_REQUEST, {
                        "error": "INVALID_REQUEST",
                        "message": "Field 'order_id' (废止单号) is required for withdrawal.",
                    }
                expected_version = body.get("expected_version")
                mut = self.pipeline.withdraw_repeal_order(
                    str(order_id),
                    actor=str(body.get("actor", "api_safety_director")),
                    reason=str(body.get("reason", "api_repeal_withdraw")),
                    expected_version=int(expected_version) if expected_version is not None else None,
                )
                return HTTPStatus.OK, mut.to_dict()

            if verb == "POST" and clean_path == "/api/v1/bridge/acl/update":
                if "expected_version" not in body or "rules" not in body:
                    return HTTPStatus.BAD_REQUEST, {
                        "error": "INVALID_REQUEST",
                        "message": "Fields 'expected_version' and 'rules' are required.",
                    }
                mut = self.pipeline.update_acl(
                    expected_version=int(body["expected_version"]),
                    rules=list(body["rules"]),
                    actor=str(body.get("actor", "api_acl_admin")),
                    reason=str(body.get("reason", "api_acl_update")),
                )
                return HTTPStatus.OK, mut.to_dict()

            return HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "message": f"Unknown route: {verb} {clean_path}"}
        except StaleVersionError as exc:
            return HTTPStatus.CONFLICT, {"error": exc.code, "message": exc.message, "details": exc.details}
        except RepealOrderConflictError as exc:
            return HTTPStatus.CONFLICT, {"error": exc.code, "message": exc.message, "details": exc.details}
        except RepealOrderNotFoundError as exc:
            return HTTPStatus.NOT_FOUND, {"error": exc.code, "message": exc.message, "details": exc.details}
        except ReceiptNotFoundError as exc:
            return HTTPStatus.NOT_FOUND, {"error": exc.code, "message": exc.message, "details": exc.details}
        except BridgeRagError as exc:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"error": exc.code, "message": exc.message, "details": exc.details}
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": "BAD_PAYLOAD", "message": str(exc)}

    @staticmethod
    def _extract_repeal_payload(body: dict[str, Any]) -> dict[str, Any]:
        """Normalize the many accepted spellings of a repeal-order request."""
        order_id = (
            body.get("order_id")
            or body.get("repeal_id")
            or body.get("repeal_order_id")
            or body.get("abolition_order_id")
            or body.get("abolition_id")
            or body.get("order_no")
            or body.get("bill_id")
            or body.get("doc_no")
            or body.get("id")
        )
        invalidated_at = (
            body.get("invalidated_at")
            or body.get("invalidated_effective_to")
            or body.get("invalidation_at")
            or body.get("repeal_effective_at")
            or body.get("repeal_date")
            or body.get("invalid_date")
            or body.get("abolished_at")
            or body.get("abolish_at")
            or body.get("backdated_at")
            or body.get("effective_to")
            or body.get("effective_end")
            or body.get("valid_to")
            or body.get("expires_at")
            or body.get("end_at")
            or body.get("effective_date")
        )
        clause_ids = (
            body.get("clause_ids")
            or body.get("target_clause_ids")
            or body.get("affected_clause_ids")
            or body.get("clause_id_list")
            or body.get("clause_refs")
            or body.get("clauses")
            or body.get("targets")
        )
        if clause_ids is None and (body.get("clause_id") or body.get("clause")):
            clause_ids = [body.get("clause_id") or body.get("clause")]
        if isinstance(clause_ids, str):
            clause_ids = [part.strip() for part in clause_ids.replace(";", ",").split(",") if part.strip()]
        if not order_id:
            return {"_error": {"error": "INVALID_REQUEST", "message": "Field 'order_id' (废止单号) is required."}}
        if not invalidated_at:
            return {
                "_error": {
                    "error": "INVALID_REQUEST",
                    "message": "Field 'invalidated_at' (倒填失效日, ISO-8601) is required.",
                }
            }
        if not clause_ids:
            return {
                "_error": {
                    "error": "INVALID_REQUEST",
                    "message": "Field 'clause_ids' (one or more clause ids) is required.",
                }
            }
        payload: dict[str, Any] = {
            "order_id": str(order_id),
            "clause_ids": [str(c) for c in clause_ids],
            "invalidated_at": str(invalidated_at),
            "actor": str(body.get("actor", "api_safety_director")),
            "reason": str(body.get("reason", "api_repeal_order")),
        }
        if body.get("family_ids") or body.get("families"):
            payload["family_ids"] = body.get("family_ids") or body.get("families")
        if body.get("idempotency_key"):
            payload["idempotency_key"] = str(body["idempotency_key"])
        if body.get("recorded_at"):
            payload["recorded_at"] = str(body["recorded_at"])
        return payload


def create_app(
    db_path: str | Path | None = None,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> BridgeRagHttpApp:
    """Create pure in-process HTTP application instance for tests or server binding."""
    return BridgeRagHttpApp(db_path=db_path, config_path=config_path, data_dir=data_dir)


def make_handler(app: BridgeRagHttpApp) -> type[BaseHTTPRequestHandler]:
    class BridgeRequestHandler(BaseHTTPRequestHandler):
        def _write_json(self, status_code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status, body = app.dispatch("GET", self.path, None)
            self._write_json(int(status), body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError as exc:
                self._write_json(int(HTTPStatus.BAD_REQUEST), {"error": "INVALID_JSON", "message": str(exc)})
                return
            status, body = app.dispatch("POST", self.path, payload)
            self._write_json(int(status), body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return BridgeRequestHandler


def run_server(host: str = "0.0.0.0", port: int = 8000, db_path: str | None = None) -> None:
    app = create_app(db_path=db_path)
    server = ThreadingHTTPServer((host, port), make_handler(app))
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Bridge inspection RAG HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args()
    run_server(host=args.host, port=args.port, db_path=args.db_path)


if __name__ == "__main__":
    main()
