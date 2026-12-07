"""SQLite WAL transactions for back-filled repeal orders (废止单) and their withdrawal.

Every repeal submission is keyed by ``order_id``:

* first submission commits the abolition effect exactly once (target clauses are
  flipped to ``ABOLISHED`` with the back-dated ``invalidated_at`` as half-open end,
  the manual epoch advances, an epoch history snapshot and a ledger event are written);
* an identical retry returns the stored order with ``idempotent_replay=True`` and does
  NOT advance the epoch or append another event;
* the same ``order_id`` with a different effect fingerprint raises
  :class:`RepealOrderConflictError`;
* withdrawal restores the pre-repeal clause status/interval snapshot, advances the
  epoch again and records a ``WITHDRAW_REPEAL_ORDER`` event.  Original receipts are
  never touched and remain queryable.
"""

from __future__ import annotations

import json
from typing import Any, Sequence

from bridge_inspect_rag.core import (
    BridgeSQLiteStore,
    EpochConflictError,
    RepealOrderConflictError,
    RepealOrderNotFoundError,
    StaleVersionError,
    compute_config_hash,
    parse_utc_timestamp,
)

from .doc_epoch_wal import MANUAL_DOMAIN_KEY, _read_current_version, _validate_clause_interval
from .repeal_contracts import (
    REPEAL_STATUS_APPLIED,
    REPEAL_STATUS_WITHDRAWN,
    RepealOrder,
)

EVENT_RECORD_REPEAL_ORDER = "RECORD_REPEAL_ORDER"
EVENT_WITHDRAW_REPEAL_ORDER = "WITHDRAW_REPEAL_ORDER"

# Alias accepted for the order identity across API/CLI/test spellings.
_ORDER_ID_KEYS = (
    "order_id", "repeal_id", "repeal_order_id", "abolition_order_id",
    "abolition_id", "order_no", "repeal_order_no", "abolition_no",
    "bill_id", "doc_no", "doc_id", "id",
)
_TARGET_KEYS = (
    "clause_ids",
    "target_clause_ids",
    "affected_clause_ids",
    "clause_id_list",
    "clause_refs",
    "clauses",
    "targets",
)
_DATE_KEYS = (
    "invalidated_at",
    "invalidated_effective_to",
    "invalidation_at",
    "repeal_effective_at",
    "repeal_date",
    "invalid_date",
    "abolished_at",
    "abolish_at",
    "backdated_at",
    "effective_to",
    "effective_end",
    "valid_to",
    "expires_at",
    "end_at",
    "effective_date",
)
_FAMILY_KEYS = ("family_ids", "families", "target_family_ids")


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_present(raw: dict[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in raw and raw[key] not in (None, "", []):
            return raw[key]
    return default


def coerce_repeal_order(raw: RepealOrder | dict[str, Any]) -> RepealOrder:
    """Normalize a repeal-order request (dataclass or alias-rich dict) into a contract."""
    if isinstance(raw, RepealOrder):
        if raw.content_hash:
            return raw
        # Ensure direct dataclass callers also get an effect fingerprint for retry checks.
        return _with_content_hash(raw, compute_config_hash(raw.effect_fingerprint()))
    if not isinstance(raw, dict):
        raise EpochConflictError("Repeal order must be a RepealOrder or mapping", {"type": type(raw).__name__})

    order_id = _first_present(raw, _ORDER_ID_KEYS)
    if not order_id:
        raise EpochConflictError(
            "Repeal order requires an order_id (废止单号)",
            {"accepted_keys": list(_ORDER_ID_KEYS)},
        )

    targets_raw = _first_present(raw, _TARGET_KEYS)
    clause_ids: list[str] = []
    if targets_raw is not None:
        if isinstance(targets_raw, str):
            clause_ids = [part.strip() for part in targets_raw.replace(";", ",").split(",") if part.strip()]
        elif isinstance(targets_raw, Sequence):
            clause_ids = [str(item) for item in targets_raw if str(item).strip()]
    single_clause = raw.get("clause_id")
    if single_clause:
        clause_ids.append(str(single_clause))
    # De-duplicate while preserving order.
    clause_ids = list(dict.fromkeys(clause_ids))

    family_raw = _first_present(raw, _FAMILY_KEYS, default=[])
    family_ids: list[str] = []
    if isinstance(family_raw, str):
        family_ids = [f.strip() for f in family_raw.replace(";", ",").split(",") if f.strip()]
    elif isinstance(family_raw, Sequence):
        family_ids = [str(f) for f in family_raw if str(f).strip()]
    family_ids = list(dict.fromkeys(family_ids))

    invalidated_at = _first_present(raw, _DATE_KEYS)
    if not invalidated_at:
        raise EpochConflictError(
            f"Repeal order {order_id} requires an invalidated_at (倒填失效日)",
            {"order_id": str(order_id), "accepted_keys": list(_DATE_KEYS)},
        )

    actor = str(raw.get("actor", "safety_director") or "safety_director")
    reason = str(raw.get("reason", "backfilled_repeal_order") or "backfilled_repeal_order")
    idempotency_key = str(raw.get("idempotency_key") or raw.get("idempotencyKey") or order_id)
    recorded_at = str(raw.get("recorded_at") or _utc_now())

    order = RepealOrder(
        order_id=str(order_id),
        clause_ids=clause_ids,
        family_ids=family_ids,
        invalidated_at=str(invalidated_at),
        recorded_at=recorded_at,
        actor=actor,
        reason=reason,
        idempotency_key=idempotency_key,
    )
    return _with_content_hash(order, compute_config_hash(order.effect_fingerprint()))


def _with_content_hash(order: RepealOrder, content_hash: str) -> RepealOrder:
    return RepealOrder(
        order_id=order.order_id,
        clause_ids=list(order.clause_ids),
        invalidated_at=order.invalidated_at,
        recorded_at=order.recorded_at,
        actor=order.actor,
        reason=order.reason,
        status=order.status,
        idempotency_key=order.idempotency_key,
        order_kind=order.order_kind,
        document_version=order.document_version,
        family_ids=list(order.family_ids),
        content_hash=content_hash,
        prior_states=dict(order.prior_states),
        applied_epoch_version=order.applied_epoch_version,
        withdrawn_epoch_version=order.withdrawn_epoch_version,
        withdrawn_at=order.withdrawn_at,
        withdraw_actor=order.withdraw_actor,
        withdraw_reason=order.withdraw_reason,
    )


def _insert_epoch_history(
    conn: Any, version: int, epoch_hash: str, now: str, source_event: str, all_clauses: list[dict[str, Any]]
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO manual_epoch_history
            (version, epoch_hash, created_at, source_event, clauses_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (version, epoch_hash, now, source_event, json.dumps(all_clauses, ensure_ascii=False, sort_keys=True)),
    )


def _resolve_family_targets(conn: Any, order: RepealOrder) -> list[str]:
    """Expand family_ids to the clause ids currently belonging to those families."""
    if not order.family_ids:
        return list(order.clause_ids)
    placeholders = ",".join("?" for _ in order.family_ids)
    rows = conn.execute(
        f"SELECT clause_id FROM manual_clauses WHERE family_id IN ({placeholders}) ORDER BY clause_id",
        tuple(order.family_ids),
    ).fetchall()
    resolved = list(order.clause_ids) + [str(r["clause_id"]) for r in rows]
    return list(dict.fromkeys(resolved))


def record_repeal_order_commit(
    store: BridgeSQLiteStore,
    order: RepealOrder | dict[str, Any],
    expected_version: int | None = None,
) -> tuple[RepealOrder, int, int, str, bool]:
    """Apply a repeal order atomically and idempotently.

    Returns ``(stored_order, previous_version, new_version, epoch_hash, replay)``.
    On an identical retry ``new_version == previous_version`` and ``replay is True``.
    """
    order = coerce_repeal_order(order)
    now = _utc_now()

    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            current_version = _read_current_version(conn, MANUAL_DOMAIN_KEY)
            if expected_version is not None and current_version != int(expected_version):
                conn.execute("ROLLBACK;")
                raise StaleVersionError(
                    f"Stale manual_epoch version on repeal order: expected {expected_version}, actual {current_version}",
                    expected=int(expected_version),
                    actual=current_version,
                )

            existing_row = conn.execute(
                "SELECT document_json FROM repeal_orders WHERE order_id = ?",
                (order.order_id,),
            ).fetchone()
            if existing_row is not None:
                stored = RepealOrder.from_dict(json.loads(existing_row["document_json"]))
                if stored.content_hash and order.content_hash and stored.content_hash != order.content_hash:
                    conn.execute("ROLLBACK;")
                    raise RepealOrderConflictError(
                        f"Repeal order {order.order_id} was already recorded with different content",
                        {
                            "order_id": order.order_id,
                            "existing_content_hash": stored.content_hash,
                            "submitted_content_hash": order.content_hash,
                        },
                    )
                state_row = conn.execute(
                    "SELECT epoch_hash FROM epoch_state WHERE domain_key = ?",
                    (MANUAL_DOMAIN_KEY,),
                ).fetchone()
                epoch_hash = str(state_row["epoch_hash"]) if state_row is not None else compute_config_hash(
                    {"version": current_version, "clauses": []}
                )
                conn.execute("COMMIT;")
                return stored, current_version, current_version, epoch_hash, True

            target_ids = _resolve_family_targets(conn, order)
            if not target_ids:
                conn.execute("ROLLBACK;")
                raise EpochConflictError(
                    f"Repeal order {order.order_id} targets no clauses",
                    {"order_id": order.order_id},
                )

            prior_states: dict[str, dict[str, Any]] = {}
            touched_payloads: dict[str, dict[str, Any]] = {}
            for clause_id in target_ids:
                row = conn.execute(
                    "SELECT payload_json FROM manual_clauses WHERE clause_id = ?",
                    (clause_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    raise EpochConflictError(
                        f"Repeal order {order.order_id} targets unknown clause_id: {clause_id}",
                        {"order_id": order.order_id, "clause_id": clause_id},
                    )
                payload = json.loads(row["payload_json"])
                prior_states[clause_id] = {
                    "status": str(payload.get("status", "ACTIVE")),
                    "effective_to": payload.get("effective_to"),
                }
                payload["status"] = "ABOLISHED"
                payload["effective_to"] = order.invalidated_at
                _validate_clause_interval(payload)
                touched_payloads[clause_id] = payload

            for clause_id, payload in touched_payloads.items():
                conn.execute(
                    "UPDATE manual_clauses SET status = ?, effective_to = ?, payload_json = ? WHERE clause_id = ?",
                    (
                        "ABOLISHED",
                        order.invalidated_at,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        clause_id,
                    ),
                )

            all_rows = conn.execute("SELECT payload_json FROM manual_clauses ORDER BY clause_id").fetchall()
            all_clauses = [json.loads(r["payload_json"]) for r in all_rows]
            new_version = current_version + 1
            new_hash = compute_config_hash({"version": new_version, "clauses": all_clauses})

            finalized = RepealOrder(
                order_id=order.order_id,
                clause_ids=target_ids,
                family_ids=list(order.family_ids),
                invalidated_at=order.invalidated_at,
                recorded_at=order.recorded_at,
                actor=order.actor,
                reason=order.reason,
                status=REPEAL_STATUS_APPLIED,
                idempotency_key=order.idempotency_key or order.order_id,
                content_hash=order.content_hash,
                prior_states=prior_states,
                applied_epoch_version=new_version,
            )
            doc_json = json.dumps(finalized.to_dict(), ensure_ascii=False, sort_keys=True)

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
                    json.dumps(
                        {"clause_count": len(all_clauses), "repeal_order": order.order_id},
                        ensure_ascii=False,
                    ),
                ),
            )
            _insert_epoch_history(conn, new_version, new_hash, now, EVENT_RECORD_REPEAL_ORDER, all_clauses)
            conn.execute(
                """
                INSERT INTO ledger_events
                    (event_type, domain_key, expected_version, new_version, epoch_hash, actor, created_at, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    EVENT_RECORD_REPEAL_ORDER,
                    MANUAL_DOMAIN_KEY,
                    expected_version if expected_version is not None else current_version,
                    new_version,
                    new_hash,
                    order.actor,
                    now,
                    json.dumps(
                        {
                            "order_id": order.order_id,
                            "idempotency_key": finalized.idempotency_key,
                            "clause_ids": target_ids,
                            "family_ids": list(order.family_ids),
                            "invalidated_at": order.invalidated_at,
                            "reason": order.reason,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            conn.execute(
                """
                INSERT INTO repeal_orders
                    (order_id, idempotency_key, status, invalidated_at, recorded_at, actor, reason,
                     target_clause_ids, content_hash, document_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    finalized.order_id,
                    finalized.idempotency_key,
                    finalized.status,
                    finalized.invalidated_at,
                    finalized.recorded_at,
                    finalized.actor,
                    finalized.reason,
                    json.dumps(target_ids, ensure_ascii=False),
                    finalized.content_hash,
                    doc_json,
                    now,
                    now,
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise

    return finalized, current_version, new_version, new_hash, False


def _recompute_clause_repeal_state(
    conn: Any, clause_id: str
) -> tuple[str, str | None] | None:
    """Compute the repeal-managed ``(status, effective_to)`` for a clause.

    The repeal-derived fields are a pure function of every repeal order touching the
    clause:

    * with one or more ACTIVE orders, the clause is ABOLISHED and the operative end is
      the earliest back-dated ``invalidated_at`` (half-open end);
    * with no ACTIVE order (all withdrawn), the baseline captured by the earliest applied
      order's ``prior_states`` is restored.

    This makes withdrawal correct regardless of the order in which overlapping orders
    are withdrawn.  Returns ``None`` when no repeal order references the clause.
    """
    rows = conn.execute("SELECT status, document_json FROM repeal_orders").fetchall()
    docs: list[tuple[str, RepealOrder]] = []
    for r in rows:
        doc = RepealOrder.from_dict(json.loads(r["document_json"]))
        if clause_id in list(doc.clause_ids):
            # The status column is authoritative inside the open withdrawal transaction
            # (the document_json is rewritten only at commit time).
            docs.append((str(r["status"]).upper(), doc))
    if not docs:
        return None

    active = [doc for col_status, doc in docs if col_status == REPEAL_STATUS_APPLIED]
    if active:
        earliest = min(active, key=lambda d: parse_utc_timestamp(d.invalidated_at))
        return "ABOLISHED", earliest.invalidated_at

    baseline_order = min(docs, key=lambda pair: (pair[1].applied_epoch_version or 0, pair[1].recorded_at, pair[1].order_id))[1]
    prior = baseline_order.prior_states.get(clause_id) or {}
    return str(prior.get("status", "ACTIVE")).upper(), prior.get("effective_to")


def withdraw_repeal_order_commit(
    store: BridgeSQLiteStore,
    order_id: str,
    actor: str = "safety_director",
    reason: str = "repeal_order_withdrawn",
    expected_version: int | None = None,
) -> tuple[RepealOrder, int, int, str, bool]:
    """Withdraw a repeal order and restore the targeted clauses' prior basis.

    Idempotent for an already-withdrawn order (returns ``already_withdrawn=True``
    without advancing the epoch).
    """
    now = _utc_now()
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            current_version = _read_current_version(conn, MANUAL_DOMAIN_KEY)
            if expected_version is not None and current_version != int(expected_version):
                conn.execute("ROLLBACK;")
                raise StaleVersionError(
                    f"Stale manual_epoch version on repeal withdrawal: expected {expected_version}, actual {current_version}",
                    expected=int(expected_version),
                    actual=current_version,
                )

            row = conn.execute(
                "SELECT document_json FROM repeal_orders WHERE order_id = ?",
                (str(order_id),),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise RepealOrderNotFoundError(str(order_id))

            order = RepealOrder.from_dict(json.loads(row["document_json"]))
            if order.status == REPEAL_STATUS_WITHDRAWN:
                state_row = conn.execute(
                    "SELECT epoch_hash FROM epoch_state WHERE domain_key = ?",
                    (MANUAL_DOMAIN_KEY,),
                ).fetchone()
                epoch_hash = str(state_row["epoch_hash"]) if state_row is not None else ""
                conn.execute("COMMIT;")
                return order, current_version, current_version, epoch_hash, True

            # Flip the order row first so clause-state recomputation excludes this
            # withdrawal while the transaction is still open.
            conn.execute(
                "UPDATE repeal_orders SET status = ?, updated_at = ? WHERE order_id = ?",
                (REPEAL_STATUS_WITHDRAWN, now, order.order_id),
            )

            # Recompute each targeted clause's repeal-managed fields from ALL repeal
            # orders touching it (remaining active orders keep their abolition; with no
            # active order the original baseline captured by the first order is restored).
            for clause_id in order.clause_ids:
                clause_row = conn.execute(
                    "SELECT payload_json FROM manual_clauses WHERE clause_id = ?",
                    (clause_id,),
                ).fetchone()
                if clause_row is None:
                    continue
                payload = json.loads(clause_row["payload_json"])
                recomputed = _recompute_clause_repeal_state(conn, clause_id)
                if recomputed is not None:
                    payload["status"], payload["effective_to"] = recomputed
                if payload.get("effective_to") is not None:
                    _validate_clause_interval(payload)
                conn.execute(
                    "UPDATE manual_clauses SET status = ?, effective_to = ?, payload_json = ? WHERE clause_id = ?",
                    (
                        payload["status"],
                        payload["effective_to"],
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        clause_id,
                    ),
                )

            all_rows = conn.execute("SELECT payload_json FROM manual_clauses ORDER BY clause_id").fetchall()
            all_clauses = [json.loads(r["payload_json"]) for r in all_rows]
            new_version = current_version + 1
            new_hash = compute_config_hash({"version": new_version, "clauses": all_clauses})

            updated = RepealOrder(
                order_id=order.order_id,
                clause_ids=list(order.clause_ids),
                family_ids=list(order.family_ids),
                invalidated_at=order.invalidated_at,
                recorded_at=order.recorded_at,
                actor=order.actor,
                reason=order.reason,
                status=REPEAL_STATUS_WITHDRAWN,
                idempotency_key=order.idempotency_key,
                order_kind=order.order_kind,
                document_version=order.document_version,
                content_hash=order.content_hash,
                prior_states=dict(order.prior_states),
                applied_epoch_version=order.applied_epoch_version,
                withdrawn_epoch_version=new_version,
                withdrawn_at=now,
                withdraw_actor=actor,
                withdraw_reason=reason,
            )
            doc_json = json.dumps(updated.to_dict(), ensure_ascii=False, sort_keys=True)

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
                    json.dumps({"clause_count": len(all_clauses), "withdrawn_repeal": order.order_id}, ensure_ascii=False),
                ),
            )
            _insert_epoch_history(conn, new_version, new_hash, now, EVENT_WITHDRAW_REPEAL_ORDER, all_clauses)
            conn.execute(
                """
                INSERT INTO ledger_events
                    (event_type, domain_key, expected_version, new_version, epoch_hash, actor, created_at, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    EVENT_WITHDRAW_REPEAL_ORDER,
                    MANUAL_DOMAIN_KEY,
                    expected_version if expected_version is not None else current_version,
                    new_version,
                    new_hash,
                    actor,
                    now,
                    json.dumps(
                        {
                            "order_id": order.order_id,
                            "clause_ids": list(order.clause_ids),
                            "invalidated_at": order.invalidated_at,
                            "reason": reason,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            conn.execute(
                """
                UPDATE repeal_orders
                SET status = ?, updated_at = ?, document_json = ?
                WHERE order_id = ?
                """,
                (REPEAL_STATUS_WITHDRAWN, now, doc_json, order.order_id),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise

    return updated, current_version, new_version, new_hash, False


def list_repeal_orders(store: BridgeSQLiteStore, status: str | None = None) -> list[RepealOrder]:
    return [RepealOrder.from_dict(doc) for doc in store.list_repeal_order_documents(status=status)]


def get_repeal_order(store: BridgeSQLiteStore, order_id: str) -> RepealOrder | None:
    doc = store.get_repeal_order_document(str(order_id))
    return RepealOrder.from_dict(doc) if doc is not None else None


def parse_order_timestamp(value: str) -> float:
    """Small helper kept here so adjudication and WAL share timestamp semantics."""
    return parse_utc_timestamp(value)
