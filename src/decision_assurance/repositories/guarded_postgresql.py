"""Opt-in DA-only PostgreSQL writer. This module has no JEV input path."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from ..audit import payload_hash
from ..decision_file import evaluate_decision_file, validate_semantics
from ..engine import DecisionAssuranceEngine
from ..persistence.postgresql import PostgresConnectionProvider
from ..provenance.evidence import EvidenceVerification, InMemoryEvidenceRegistry, evidence_binding
from ..tenancy import TenantContext
from ..validation import ContractValidator
from .postgresql import PostgresDecisionRepository
from .protocols import GuardedDecisionConflict, IdempotencyWrite
from .sqlite import IdempotencyConflict

_REASONS = frozenset(
    {
        "DA_EVIDENCE_OUTSIDE_WINDOW",
        "DA_EVIDENCE_REVOKED",
        "DA_GUARD_AUTHORITY_MISSING",
        "DA_GUARD_COMMIT_REQUIRED",
        "DA_GUARD_EVIDENCE_SET_CHANGED",
        "DA_GUARD_IMMUTABLE_CASE",
        "DA_GUARD_REVIEW_REQUIRED",
        "DA_GUARD_REVIEW_CHANGED",
        "DA_GUARD_VERIFIER_REQUIRED",
        "DA_GUARD_INVALID_REVOCATION",
        "DA_GUARD_TENANT_MISMATCH",
    }
)


@dataclass(frozen=True)
class SourceVerification:
    """Already checked by the independent DA verifier, before opening the write."""

    evidence_id: str
    verification_id: str
    verified_at: datetime
    valid_until: datetime


class GuardedPostgresDecisionRepository(PostgresDecisionRepository):
    def __init__(
        self,
        connections: PostgresConnectionProvider,
        approvals: PostgresConnectionProvider,
        verifier: PostgresConnectionProvider,
    ) -> None:
        super().__init__(connections)
        self._approvals = approvals
        self._verifier = verifier
        connections.assert_safe_application_role()
        approvals.assert_safe_runtime_role("decision_assurance_guard_approver")
        verifier.assert_safe_runtime_role("decision_assurance_guard_verifier")
        for provider, expected in (
            (connections, (False, False)),
            (approvals, (True, False)),
            (verifier, (False, True)),
        ):
            with provider.tenant_connection(TenantContext("da-guard-startup")) as connection:
                roles = connection.execute(
                    """
                    SELECT pg_has_role(session_user, 'decision_assurance_guard_approver', 'MEMBER') AS approval,
                           pg_has_role(session_user, 'decision_assurance_guard_verifier', 'MEMBER') AS verifier
                    """
                ).fetchone()
                if roles is None or (roles["approval"], roles["verifier"]) != expected:
                    raise ValueError("DA_GUARD_DATABASE_ROLES_MUST_BE_SEPARATE")

    @contextmanager
    def _transaction(
        self, provider: PostgresConnectionProvider, tenant: TenantContext
    ) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        try:
            with provider.tenant_connection(tenant) as connection:
                # The read after acquiring a contested lock must use a fresh snapshot.
                isolation = connection.execute("SHOW transaction_isolation").fetchone()
                if isolation is None or isolation["transaction_isolation"] != "read committed":
                    raise GuardedDecisionConflict("DA_GUARD_ISOLATION_REQUIRED")
                yield connection
        except psycopg.Error as error:
            if error.diag.message_primary in _REASONS:
                raise GuardedDecisionConflict(error.diag.message_primary) from None
            if error.sqlstate in {"55P03", "40001", "40P01"}:
                raise GuardedDecisionConflict("DA_GUARD_CONCURRENT_WRITE") from None
            raise

    @staticmethod
    def _tenant_lock(
        connection: psycopg.Connection[dict[str, Any]],
        tenant: TenantContext,
        *,
        exclusive: bool = False,
    ) -> None:
        connection.execute(
            "SELECT decision_assurance_guard.lock_tenant(%s, %s)", (tenant.tenant_id, exclusive)
        )

    @staticmethod
    def _current_document(
        connection: psycopg.Connection[dict[str, Any]], tenant: TenantContext, decision_id: str
    ) -> dict[str, Any]:
        row = connection.execute(
            "SELECT document_json FROM decisions WHERE tenant_id=%s AND decision_id=%s",
            (tenant.tenant_id, decision_id),
        ).fetchone()
        if row is None:
            raise GuardedDecisionConflict("DA_GUARD_CASE_NOT_FOUND")
        return cast(dict[str, Any], row["document_json"])

    @staticmethod
    def _bound(
        connection: psycopg.Connection[dict[str, Any]], tenant: TenantContext, decision_id: str
    ) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM decision_assurance_guard.bound_cases WHERE tenant_id=%s AND decision_id=%s",
                (tenant.tenant_id, decision_id),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _records(
        connection: psycopg.Connection[dict[str, Any]], tenant: TenantContext, decision_id: str
    ) -> list[EvidenceVerification]:
        rows = connection.execute(
            """
            SELECT v.*, (v.revoked OR a.source_revoked OR a.verifier_revoked) AS inactive
            FROM decision_assurance_guard.verifications v
            JOIN decision_assurance_guard.authority a USING (tenant_id)
            WHERE v.tenant_id=%s AND v.decision_id=%s ORDER BY evidence_id
            """,
            (tenant.tenant_id, decision_id),
        ).fetchall()
        return [
            EvidenceVerification(
                row["verification_id"],
                row["tenant_id"],
                row["decision_id"],
                row["evidence_id"],
                row["generator_id"],
                row["validator_id"],
                row["binding_hash"],
                row["verified_at"],
                row["valid_until"],
                row["inactive"],
            )
            for row in rows
        ]

    def get_verified(
        self, tenant_id: str, decision_id: str, evidence_id: str
    ) -> EvidenceVerification | None:
        tenant = TenantContext(tenant_id)
        with self._transaction(self._connections, tenant) as connection:
            return next(
                (
                    record
                    for record in self._records(connection, tenant, decision_id)
                    if record.evidence_id == evidence_id
                ),
                None,
            )

    def create_decision(
        self,
        tenant: TenantContext,
        document: dict[str, Any],
        events: list[dict[str, Any]] | None = None,
        idempotency: IdempotencyWrite | None = None,
    ) -> None:
        if any(item["status"] == "VERIFIED" for item in document["evidence"]):
            raise GuardedDecisionConflict("DA_GUARD_VERIFIER_REQUIRED")
        super().create_decision(tenant, document, events, idempotency)

    def materialize(
        self,
        tenant: TenantContext,
        expected_document: dict[str, Any],
        context_digest: str,
        verifier_id: str,
        records: Sequence[SourceVerification],
        correlation_id: str,
    ) -> None:
        decision_id = expected_document["decision_id"]
        with self._transaction(self._verifier, tenant) as connection:
            self._tenant_lock(connection, tenant)
            self._lock_decision(connection, tenant, decision_id)
            before = self._current_document(connection, tenant, decision_id)
            if before != expected_document or before["status"] != "DRAFT":
                raise GuardedDecisionConflict("DA_GUARD_REVIEW_CHANGED")
            if self._bound(connection, tenant, decision_id):
                raise GuardedDecisionConflict("DA_GUARD_IMMUTABLE_CASE")
            updated = deepcopy(before)
            generator_id = before["created_by"]["id"]
            by_id = {record.evidence_id: record for record in records}
            sources = updated["evidence"]
            if (
                not verifier_id
                or verifier_id == generator_id
                or not sources
                or set(by_id) != {source["id"] for source in sources}
                or len(by_id) != len(records)
                or len(sources) != len(records)
                or any(not record.verification_id for record in records)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", context_digest)
                or any(
                    source["status"] != "UNVERIFIED"
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", source.get("content_hash", ""))
                    for source in sources
                )
                or not any(
                    requirement["mandatory"] and requirement["required_role"] == "APPROVER"
                    for requirement in before["review_requirements"]
                )
            ):
                raise GuardedDecisionConflict("DA_GUARD_EVIDENCE_SET_CHANGED")
            connection.execute(
                "INSERT INTO decision_assurance_guard.authority (tenant_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (tenant.tenant_id,),
            )
            connection.execute(
                "INSERT INTO decision_assurance_guard.bound_cases VALUES (%s,%s,%s)",
                (tenant.tenant_id, decision_id, context_digest),
            )
            binding_input = {
                "decision_id": decision_id,
                "claims": updated["claims"],
                "policies": updated["policies"],
                "policy_version": ",".join(policy["version"] for policy in updated["policies"])
                or "none",
            }
            for source in sources:
                source["status"] = "VERIFIED"
                record = by_id[source["id"]]
                connection.execute(
                    """
                    INSERT INTO decision_assurance_guard.verifications
                    (tenant_id, decision_id, evidence_id, verification_id, generator_id, validator_id,
                     binding_hash, verified_at, valid_until) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        tenant.tenant_id,
                        decision_id,
                        source["id"],
                        record.verification_id,
                        generator_id,
                        verifier_id,
                        evidence_binding(binding_input, source),
                        record.verified_at,
                        record.valid_until,
                    ),
                )
            occurred_at = self._db_now(connection).isoformat()
            updated["updated_at"] = occurred_at
            event = {
                "event_id": f"{decision_id}:evidence:{len(before['audit_events']) + 1}",
                "event_type": "evidence.materialized",
                "occurred_at": occurred_at,
                "actor": {"id": verifier_id, "role": "VALIDATOR", "kind": "SERVICE"},
                "from_status": "DRAFT",
                "to_status": "DRAFT",
                "reason_codes": ["DA_EVIDENCE_MATERIALIZED"],
                "payload_hash": payload_hash([record.verification_id for record in records]),
                "previous_event_hash": payload_hash(before["audit_events"][-1])
                if before["audit_events"]
                else None,
                "tenant_id": tenant.tenant_id,
                "correlation_id": correlation_id,
                "source_channel": "api",
            }
            updated["audit_events"].append(event)
            ContractValidator().validate("decision-file", updated)
            validate_semantics(updated)
            self._write_result(connection, tenant, updated, None, [event], None, before)

    @staticmethod
    def _db_now(connection: psycopg.Connection[dict[str, Any]]) -> datetime:
        row = connection.execute("SELECT clock_timestamp() AS ts").fetchone()
        if row is None or not isinstance(row["ts"], datetime):
            raise GuardedDecisionConflict("DA_GUARD_CLOCK_UNAVAILABLE")
        return row["ts"]

    def save_result(
        self,
        tenant: TenantContext,
        document: dict[str, Any],
        report: dict[str, Any] | None,
        events: list[dict[str, Any]],
        idempotency: IdempotencyWrite | None = None,
        *,
        expected_document: dict[str, Any],
    ) -> None:
        decision_id = document["decision_id"]
        with self._transaction(self._connections, tenant) as connection:
            self._tenant_lock(connection, tenant)
            self._lock_decision(connection, tenant, decision_id)
            self._write_result(
                connection, tenant, document, report, events, idempotency, expected_document
            )
            if (
                document["status"] == "REVIEW"
                and document["decision_outcome"] == "PASS"
                and self._bound(connection, tenant, decision_id)
            ):
                connection.execute(
                    """
                    INSERT INTO decision_assurance_guard.reviews
                    SELECT tenant_id, %s, %s, %s, revision
                    FROM decision_assurance_guard.authority WHERE tenant_id=%s
                    """,
                    (decision_id, uuid4().hex, Jsonb(document), tenant.tenant_id),
                )

    def review_reference(self, tenant: TenantContext, document: dict[str, Any]) -> str | None:
        with self._transaction(self._connections, tenant) as connection:
            row = connection.execute(
                """
                SELECT r.review_ref FROM decision_assurance_guard.reviews r
                JOIN decision_assurance_guard.authority a USING (tenant_id)
                WHERE r.tenant_id=%s AND r.decision_id=%s AND r.document_json=%s AND r.revision=a.revision
                """,
                (tenant.tenant_id, document["decision_id"], Jsonb(document)),
            ).fetchone()
            return cast(str, row["review_ref"]) if row is not None else None

    def get_idempotency(
        self, tenant: TenantContext, actor_id: str, operation: str, key: str, request_hash: str
    ) -> tuple[int, dict[str, Any]] | None:
        prefix, suffix = "decision:transition:", ":APPROVED"
        if not (operation.startswith(prefix) and operation.endswith(suffix)):
            return super().get_idempotency(tenant, actor_id, operation, key, request_hash)

        with self._transaction(self._connections, tenant) as connection:
            row = connection.execute(
                """
                SELECT b.decision_id IS NOT NULL AS protected,
                    i.actor_id, i.request_key, i.request_hash AS intent_hash,
                    r.review_ref IS NOT NULL AS has_receipt, d.document_json,
                    cache.request_hash AS cache_hash, cache.status_code, cache.response_json
                FROM decisions d
                LEFT JOIN decision_assurance_guard.bound_cases b USING (tenant_id, decision_id)
                LEFT JOIN decision_assurance_guard.approval_intents i USING (tenant_id, decision_id)
                LEFT JOIN decision_assurance_guard.approval_receipts r
                    ON (r.tenant_id, r.decision_id, r.review_ref) =
                       (i.tenant_id, i.decision_id, i.review_ref)
                LEFT JOIN idempotency cache ON cache.tenant_id=d.tenant_id
                    AND (cache.actor_id, cache.operation, cache.idempotency_key) = (%s,%s,%s)
                WHERE d.tenant_id=%s AND d.decision_id=%s
                """,
                (actor_id, operation, key, tenant.tenant_id, operation[len(prefix) : -len(suffix)]),
            ).fetchone()
        if row is None:
            return None
        if row["protected"]:
            if row["has_receipt"] and (row["actor_id"], row["request_key"]) == (actor_id, key):
                if row["intent_hash"] != request_hash:
                    raise IdempotencyConflict("IDEMPOTENCY_KEY_REUSED")
                document = cast(dict[str, Any], row["document_json"])
                if document["status"] != "APPROVED":
                    raise GuardedDecisionConflict("DA_GUARD_REPLAY_UNPROVEN")
                return 200, document
            if row["cache_hash"] is not None:
                raise GuardedDecisionConflict("DA_GUARD_REPLAY_UNPROVEN")
            return None
        if row["cache_hash"] is None:
            return None
        if row["cache_hash"] != request_hash:
            raise IdempotencyConflict("IDEMPOTENCY_KEY_REUSED")
        return int(row["status_code"]), dict(row["response_json"])

    def save_guarded_approval(
        self,
        tenant: TenantContext,
        document: dict[str, Any],
        events: list[dict[str, Any]],
        idempotency: IdempotencyWrite,
        *,
        review_ref: str,
        expected_document: dict[str, Any],
    ) -> None:
        decision_id = document["decision_id"]
        approver_id, _, request_key, request_hash, _, _ = idempotency
        with self._transaction(self._approvals, tenant) as connection:
            self._tenant_lock(connection, tenant)
            self._lock_decision(connection, tenant, decision_id)
            before = self._current_document(connection, tenant, decision_id)
            if before != expected_document or before["status"] != "REVIEW":
                raise GuardedDecisionConflict("DA_GUARD_REVIEW_CHANGED")
            now = self._db_now(connection)
            connection.execute(
                "SELECT decision_assurance_guard.check_evidence(%s,%s,%s,%s)",
                (tenant.tenant_id, decision_id, Jsonb(before), now),
            )
            row = connection.execute(
                """
                SELECT FROM decision_assurance_guard.reviews r
                JOIN decision_assurance_guard.authority a USING (tenant_id)
                WHERE r.tenant_id=%s AND r.decision_id=%s AND r.review_ref=%s
                    AND r.document_json=%s AND r.revision=a.revision
                """,
                (tenant.tenant_id, decision_id, review_ref, Jsonb(before)),
            ).fetchone()
            if row is None:
                raise GuardedDecisionConflict("DA_GUARD_REVIEW_CHANGED")
            records = self._records(connection, tenant, decision_id)
            if any(record.validator_id == approver_id for record in records):
                raise GuardedDecisionConflict("DA_GUARD_APPROVER_IS_VERIFIER")
            _, evaluation = evaluate_decision_file(
                before,
                engine=DecisionAssuranceEngine(
                    evidence_registry=InMemoryEvidenceRegistry(records),
                    tenant_id=tenant.tenant_id,
                    generator_id=before["created_by"]["id"],
                    clock=lambda: now,
                ),
            )
            if evaluation.outcome.value != "PASS":
                raise GuardedDecisionConflict("DA_GUARD_REVIEW_CHANGED")
            connection.execute(
                """
                INSERT INTO decision_assurance_guard.approval_intents
                    (tenant_id, decision_id, review_ref, actor_id, request_key, request_hash)
                VALUES (%s,%s,%s,%s,%s,%s)
                """,
                (tenant.tenant_id, decision_id, review_ref, approver_id, request_key, request_hash),
            )
            self._write_result(connection, tenant, document, None, events, idempotency, before)

    def revoke(
        self,
        tenant: TenantContext,
        decision_id: str,
        *,
        scope: Literal["case", "source", "verifier"],
        actor_id: str,
        correlation_id: str,
    ) -> None:
        with self._transaction(self._verifier, tenant) as connection:
            self._tenant_lock(connection, tenant, exclusive=scope != "case")
            self._lock_decision(connection, tenant, decision_id)
            if not self._bound(connection, tenant, decision_id):
                raise GuardedDecisionConflict("DA_GUARD_CASE_NOT_FOUND")
            if scope == "case":
                changed = connection.execute(
                    """
                    UPDATE decision_assurance_guard.verifications SET revoked=true
                    WHERE tenant_id=%s AND decision_id=%s AND NOT revoked
                    """,
                    (tenant.tenant_id, decision_id),
                )
            else:
                changed = connection.execute(
                    """
                    UPDATE decision_assurance_guard.authority SET revision=revision+1,
                      source_revoked=source_revoked OR %s, verifier_revoked=verifier_revoked OR %s
                    WHERE tenant_id=%s
                      AND ((%s AND NOT source_revoked) OR (%s AND NOT verifier_revoked))
                    """,
                    (
                        scope == "source",
                        scope == "verifier",
                        tenant.tenant_id,
                        scope == "source",
                        scope == "verifier",
                    ),
                )
            if not changed.rowcount:
                return
            self._insert_audit(
                connection,
                tenant,
                decision_id,
                {
                    "event_id": f"{decision_id}:revocation:{uuid4().hex}",
                    "event_type": "evidence.revoked",
                    "tenant_id": tenant.tenant_id,
                    "correlation_id": correlation_id,
                    "occurred_at": self._db_now(connection).isoformat(),
                    "actor": {"id": actor_id, "role": "VALIDATOR", "kind": "SERVICE"},
                    "reason_codes": [f"DA_EVIDENCE_REVOKED_{scope.upper()}"],
                },
            )
