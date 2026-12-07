"""Standard-library ThreadingHTTPServer JSON API for bridge inspection RAG."""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from bridge_inspect_rag.core import BridgeRagError, StaleVersionError
from bridge_inspect_rag.pipeline import BridgeInspectionPipeline

REGISTERED_ROUTES: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL epoch check"},
    {"method": "GET", "path": "/routes", "summary": "List registered JSON endpoints"},
    {"method": "GET", "path": "/api/v1/bridge/state", "summary": "Inspect manual/ACL epoch versions and cache stats"},
    {"method": "GET", "path": "/api/v1/bridge/receipts", "summary": "List recent disposition audit receipts"},
    {"method": "GET", "path": "/api/v1/bridge/reconcile", "summary": "Reconcile receipt digests and check anti-leak invariants"},
    {"method": "POST", "path": "/api/v1/bridge/ask", "summary": "Run multi-turn inspection RAG and issue disposition work-order"},
    {"method": "POST", "path": "/api/v1/bridge/ledger/publish", "summary": "Publish manual clauses with optimistic version lock"},
    {"method": "POST", "path": "/api/v1/bridge/ledger/revoke", "summary": "Revoke/abolish a manual clause and invalidate caches"},
    {"method": "POST", "path": "/api/v1/bridge/acl/update", "summary": "Update bridge-section ACL rules and invalidate caches"},
]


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

    def dispatch(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        clean_path = urlparse(path).path.rstrip("/") or "/"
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
                return HTTPStatus.OK, {"receipts": self.pipeline.receipts.list_recent_receipts(limit=20)}
            if verb == "GET" and clean_path == "/api/v1/bridge/reconcile":
                return HTTPStatus.OK, self.pipeline.receipts.reconcile_receipts().to_dict()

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
        except BridgeRagError as exc:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"error": exc.code, "message": exc.message, "details": exc.details}
        except (KeyError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": "BAD_PAYLOAD", "message": str(exc)}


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
