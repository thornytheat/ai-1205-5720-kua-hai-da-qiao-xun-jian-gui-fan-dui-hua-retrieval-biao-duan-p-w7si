"""SQLite WAL optimistic-concurrency ledger for bridge manual epochs and ACL policies."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Sequence

from bridge_inspect_rag.bridge_section_acl.contracts import AclRule
from bridge_inspect_rag.core import (
    BridgeSQLiteStore,
    EpochConflictError,
    StaleVersionError,
    compute_config_hash,
    parse_utc_timestamp,
)
from bridge_inspect_rag.manual_epoch_pruner.contracts import ManualClauseRecord

MANUAL_DOMAIN_KEY = "manual_epoch"
ACL_DOMAIN_KEY = "acl_epoch"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_clause_dict(raw: ManualClauseRecord | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw, ManualClauseRecord):
        return raw.to_dict()
    return {
        "clause_id": str(raw["clause_id"]),
        "family_id": str(raw["family_id"]),
        "manual_version": int(raw.get("manual_version", 1)),
        "title": str(raw.get("title", "")),
        "text": str(raw["text"]),
        "section_code": str(raw.get("section_code", "*")),
        "contract_lot": str(raw.get("contract_lot", "*")),
        "effective_from": str(raw["effective_from"]),
        "effective_to": raw.get("effective_to"),
        "status": str(raw.get("status", "ACTIVE")).upper(),
        "component_type": str(raw.get("component_type", "")),
        "thresholds": dict(raw.get("thresholds", {})),
        "ips_propensity": float(raw.get("ips_propensity", 1.0)),
    }


def _normalize_acl_dict(raw: AclRule | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw, AclRule):
        return raw.to_dict()
    return {
        "rule_id": str(raw["rule_id"]),
        "role": str(raw["role"]),
        "section_code": str(raw["section_code"]),
        "contract_lot": str(raw["contract_lot"]),
        "effect": str(raw["effect"]).upper(),
        "priority_tier": int(raw.get("priority_tier", 10)),
        "policy_version": int(raw.get("policy_version", 1)),
        "valid_from": raw.get("valid_from"),
        "valid_to": raw.get("valid_to"),
        "reason": str(raw.get("reason", "")),
    }


def _validate_clause_interval(clause: dict[str, Any]) -> None:
    eff_from = parse_utc_timestamp(clause["effective_from"])
    if clause.get("effective_to") is not None:
        eff_to = parse_utc_timestamp(str(clause["effective_to"]))
        if eff_to <= eff_from:
            raise EpochConflictError(
                f"Clause {clause['clause_id']} has invalid half-open interval "
                f"[{clause['effective_from']}, {clause['effective_to']})",
                {"clause_id": clause["clause_id"]},
            )


def _read_current_version(conn: Any, domain_key: str) -> int:
    row = conn.execute(
        "SELECT version FROM epoch_state WHERE domain_key = ?",
        (domain_key,),
    ).fetchone()
    return int(row["version"]) if row is not None else 0


def commit_manual_clauses(
    store: BridgeSQLiteStore,
    expected_version: int,
    clauses: Sequence[ManualClauseRecord | dict[str, Any]],
    actor: str = "system",
    reason: str = "manual_publish",
) -> tuple[int, int, str, list[str]]:
    """Atomically publish/upsert manual clauses under SQLite WAL optimistic lock."""
    normalized = [_normalize_clause_dict(c) for c in clauses]
    for item in normalized:
        _validate_clause_interval(item)

    now = _utc_now()
    affected = [c["clause_id"] for c in normalized]

    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            current_version = _read_current_version(conn, MANUAL_DOMAIN_KEY)
            if current_version != expected_version:
                conn.execute("ROLLBACK;")
                raise StaleVersionError(
                    f"Stale manual_epoch version: expected {expected_version}, actual {current_version}",
                    expected=expected_version,
                    actual=current_version,
                )

            for c in normalized:
                conn.execute(
                    """
                    INSERT INTO manual_clauses
                    (clause_id, family_id, manual_version, section_code, contract_lot,
                     effective_from, effective_to, status, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(clause_id) DO UPDATE SET
                        family_id=excluded.family_id,
                        manual_version=excluded.manual_version,
                        section_code=excluded.section_code,
                        contract_lot=excluded.contract_lot,
                        effective_from=excluded.effective_from,
                        effective_to=excluded.effective_to,
                        status=excluded.status,
                        payload_json=excluded.payload_json
                    """,
                    (
                        c["clause_id"],
                        c["family_id"],
                        c["manual_version"],
                        c["section_code"],
                        c["contract_lot"],
                        c["effective_from"],
                        c["effective_to"],
                        c["status"],
                        json.dumps(c, ensure_ascii=False, sort_keys=True),
                    ),
                )

            all_rows = conn.execute("SELECT payload_json FROM manual_clauses ORDER BY clause_id").fetchall()
            all_clauses = [json.loads(r["payload_json"]) for r in all_rows]
            new_version = current_version + 1
            new_hash = compute_config_hash({"version": new_version, "clauses": all_clauses})

            conn.execute(
                """
                INSERT INTO epoch_state (domain_key, version, epoch_hash, updated_at, payload_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(domain_key) DO UPDATE SET
                    version=excluded.version,
                    epoch_hash=excluded.epoch_hash,
                    updated_at=excluded.updated_at,
                    payload_json=excluded.payload_json
                """,
                (
                    MANUAL_DOMAIN_KEY,
                    new_version,
                    new_hash,
                    now,
                    json.dumps({"clause_count": len(all_clauses), "reason": reason}, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT INTO ledger_events
                (event_type, domain_key, expected_version, new_version, epoch_hash, actor, created_at, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "PUBLISH_MANUAL_CLAUSES",
                    MANUAL_DOMAIN_KEY,
                    expected_version,
                    new_version,
                    new_hash,
                    actor,
                    now,
                    json.dumps({"affected_ids": affected, "reason": reason}, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO manual_epoch_history
                    (version, epoch_hash, created_at, source_event, clauses_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    new_version,
                    new_hash,
                    now,
                    "PUBLISH_MANUAL_CLAUSES",
                    json.dumps(all_clauses, ensure_ascii=False, sort_keys=True),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise

    return current_version, new_version, new_hash, affected


def commit_clause_revocation(
    store: BridgeSQLiteStore,
    expected_version: int,
    clause_id: str,
    effective_to: str,
    actor: str = "system",
    reason: str = "clause_abolished",
) -> tuple[int, int, str]:
    """Revoke/abolish an existing clause under optimistic version locking."""
    now = _utc_now()
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            current_version = _read_current_version(conn, MANUAL_DOMAIN_KEY)
            if current_version != expected_version:
                conn.execute("ROLLBACK;")
                raise StaleVersionError(
                    f"Stale manual_epoch version on revoke: expected {expected_version}, actual {current_version}",
                    expected=expected_version,
                    actual=current_version,
                )
            row = conn.execute(
                "SELECT payload_json FROM manual_clauses WHERE clause_id = ?",
                (clause_id,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise EpochConflictError(f"Unknown clause_id: {clause_id}", {"clause_id": clause_id})

            payload = json.loads(row["payload_json"])
            payload["status"] = "ABOLISHED"
            payload["effective_to"] = effective_to
            _validate_clause_interval(payload)

            conn.execute(
                "UPDATE manual_clauses SET status = ?, effective_to = ?, payload_json = ? WHERE clause_id = ?",
                ("ABOLISHED", effective_to, json.dumps(payload, ensure_ascii=False, sort_keys=True), clause_id),
            )

            all_rows = conn.execute("SELECT payload_json FROM manual_clauses ORDER BY clause_id").fetchall()
            all_clauses = [json.loads(r["payload_json"]) for r in all_rows]
            new_version = current_version + 1
            new_hash = compute_config_hash({"version": new_version, "clauses": all_clauses})

            conn.execute(
                """
                INSERT INTO epoch_state (domain_key, version, epoch_hash, updated_at, payload_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(domain_key) DO UPDATE SET
                    version=excluded.version,
                    epoch_hash=excluded.epoch_hash,
                    updated_at=excluded.updated_at,
                    payload_json=excluded.payload_json
                """,
                (
                    MANUAL_DOMAIN_KEY,
                    new_version,
                    new_hash,
                    now,
                    json.dumps({"clause_count": len(all_clauses), "revoked": clause_id}, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT INTO ledger_events
                (event_type, domain_key, expected_version, new_version, epoch_hash, actor, created_at, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "REVOKE_MANUAL_CLAUSE",
                    MANUAL_DOMAIN_KEY,
                    expected_version,
                    new_version,
                    new_hash,
                    actor,
                    now,
                    json.dumps({"clause_id": clause_id, "effective_to": effective_to, "reason": reason}, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO manual_epoch_history
                    (version, epoch_hash, created_at, source_event, clauses_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    new_version,
                    new_hash,
                    now,
                    "REVOKE_MANUAL_CLAUSE",
                    json.dumps(all_clauses, ensure_ascii=False, sort_keys=True),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise

    return current_version, new_version, new_hash


def commit_acl_rules(
    store: BridgeSQLiteStore,
    expected_version: int,
    rules: Sequence[AclRule | dict[str, Any]],
    actor: str = "acl_admin",
    reason: str = "acl_policy_update",
) -> tuple[int, int, str, list[str]]:
    """Atomically upsert bridge-section ACL rules under optimistic version lock."""
    normalized = [_normalize_acl_dict(r) for r in rules]
    now = _utc_now()
    affected = [r["rule_id"] for r in normalized]

    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            current_version = _read_current_version(conn, ACL_DOMAIN_KEY)
            if current_version != expected_version:
                conn.execute("ROLLBACK;")
                raise StaleVersionError(
                    f"Stale acl_epoch version: expected {expected_version}, actual {current_version}",
                    expected=expected_version,
                    actual=current_version,
                )

            for r in normalized:
                conn.execute(
                    """
                    INSERT INTO acl_policies
                    (rule_id, policy_version, effect, priority_tier, payload_json)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(rule_id) DO UPDATE SET
                        policy_version=excluded.policy_version,
                        effect=excluded.effect,
                        priority_tier=excluded.priority_tier,
                        payload_json=excluded.payload_json
                    """,
                    (
                        r["rule_id"],
                        r["policy_version"],
                        r["effect"],
                        r["priority_tier"],
                        json.dumps(r, ensure_ascii=False, sort_keys=True),
                    ),
                )

            all_rows = conn.execute("SELECT payload_json FROM acl_policies ORDER BY rule_id").fetchall()
            all_rules = [json.loads(r["payload_json"]) for r in all_rows]
            new_version = current_version + 1
            new_hash = compute_config_hash({"version": new_version, "rules": all_rules})

            conn.execute(
                """
                INSERT INTO epoch_state (domain_key, version, epoch_hash, updated_at, payload_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(domain_key) DO UPDATE SET
                    version=excluded.version,
                    epoch_hash=excluded.epoch_hash,
                    updated_at=excluded.updated_at,
                    payload_json=excluded.payload_json
                """,
                (
                    ACL_DOMAIN_KEY,
                    new_version,
                    new_hash,
                    now,
                    json.dumps({"rule_count": len(all_rules), "reason": reason}, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT INTO ledger_events
                (event_type, domain_key, expected_version, new_version, epoch_hash, actor, created_at, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "UPDATE_ACL_RULES",
                    ACL_DOMAIN_KEY,
                    expected_version,
                    new_version,
                    new_hash,
                    actor,
                    now,
                    json.dumps({"affected_ids": affected, "reason": reason}, ensure_ascii=False),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise

    return current_version, new_version, new_hash, affected
