from __future__ import annotations

import copy
import json
import re
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any, cast

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from ...audit import payload_hash
from ...authorization import Permission
from ...decision_file import (
    bind_approval,
    evaluate_decision_file,
    validate_initial_authority,
    validate_semantics,
)
from ...engine import DecisionAssuranceEngine
from ...identity import ActorKind, Identity, Role
from ...repositories.protocols import DecisionRepository, IdempotencyWrite
from ...repositories.sqlite import IdempotencyConflict
from ...transitions import TransitionPolicy, TransitionRejected
from ...validation import ContractValidationError, ContractValidator
from ..dependencies import get_identity, require, require_idempotency_key, require_one_of
from ..errors import ApiError
from ..schemas import AuditPage, TransitionRequest

router = APIRouter(prefix="/v1/decisions", tags=["decisions"])


def _repository(request: Request) -> DecisionRepository:
    return cast(DecisionRepository, request.app.state.repository)


def _operation(
    request: Request, identity: Identity, key: str, operation: str, payload: Any
) -> tuple[str, tuple[int, dict[str, Any]] | None]:
    digest = payload_hash(payload)
    try:
        replay = _repository(request).get_idempotency(
            identity.tenant, identity.actor_id, operation, key, digest
        )
    except IdempotencyConflict as error:
        raise ApiError(409, "CONFLICT", {"reason_code": "IDEMPOTENCY_KEY_REUSED"}) from error
    return digest, replay


def _idempotency_write(
    identity: Identity,
    key: str,
    operation: str,
    digest: str,
    status: int,
    body: dict[str, Any],
) -> IdempotencyWrite:
    return identity.actor_id, operation, key, digest, status, body


def _actor(identity: Identity, permission: Permission) -> dict[str, str]:
    preferred = {
        Permission.DECISION_CREATE: Role.GENERATOR,
        Permission.DECISION_EVALUATE: Role.VALIDATOR,
        Permission.DECISION_VALIDATE: Role.VALIDATOR,
        Permission.DECISION_APPROVE: Role.APPROVER,
    }.get(permission)
    role = preferred if preferred in identity.roles else identity.role
    return {"id": identity.actor_id, "role": role.value, "kind": identity.kind.value}


@router.get("")
def list_decisions(
    request: Request,
    identity: Identity = Depends(get_identity),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    require(request, identity, Permission.DECISION_READ)
    if set(request.query_params).difference({"limit", "offset"}):
        raise ApiError(422, "INVALID_REQUEST")
    return {
        "items": _repository(request).list_decisions(identity.tenant, limit=limit, offset=offset),
        "limit": limit,
        "offset": offset,
    }


@router.post("", status_code=201)
async def create_decision(
    request: Request,
    response: Response,
    identity: Identity = Depends(get_identity),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    require(request, identity, Permission.DECISION_CREATE)
    key = require_idempotency_key(idempotency_key)
    try:
        body = cast(dict[str, Any], await request.json())
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ApiError(422, "INVALID_REQUEST") from error
    try:
        ContractValidator().validate("decision-file", body)
        validate_semantics(body)
        validate_initial_authority(body, untrusted=True)
    except (ContractValidationError, ValueError) as error:
        raise ApiError(422, "INVALID_REQUEST", {"validation": str(error)}) from error
    if body["created_by"] != _actor(identity, Permission.DECISION_CREATE):
        raise ApiError(403, "FORBIDDEN", {"reason_code": "ACTOR_SPOOFING"})
    action = body["canonical_action"]
    if action is not None and action["tenant_id"] != identity.tenant.tenant_id:
        raise ApiError(403, "FORBIDDEN", {"reason_code": "CROSS_TENANT_ACTION"})
    digest, replay = _operation(request, identity, key, "decision:create", body)
    if replay:
        response.status_code = replay[0]
        return replay[1]
    document = copy.deepcopy(body)
    event = {
        "event_id": f"{document['decision_id']}:created:1",
        "event_type": "decision.created",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "actor": _actor(identity, Permission.DECISION_CREATE),
        "from_status": None,
        "to_status": "DRAFT",
        "reason_codes": ["DECISION_CREATED"],
        "payload_hash": payload_hash(body),
        "previous_event_hash": None,
        "tenant_id": identity.tenant.tenant_id,
        "correlation_id": request.state.correlation_id,
        "source_channel": "api",
    }
    document["audit_events"].append(event)
    try:
        _repository(request).create_decision(
            identity.tenant,
            document,
            [event],
            _idempotency_write(identity, key, "decision:create", digest, 201, document),
        )
    except sqlite3.IntegrityError as error:
        raise ApiError(409, "CONFLICT", {"reason_code": "DECISION_ALREADY_EXISTS"}) from error
    return document


@router.get("/{decision_id}")
def get_decision(
    request: Request,
    response: Response,
    decision_id: str,
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    require(request, identity, Permission.DECISION_READ)
    document = _repository(request).get_decision(identity.tenant, decision_id)
    if document is None:
        raise ApiError(404, "NOT_FOUND")
    review_reference = getattr(_repository(request), "review_reference", None)
    if review_reference is not None and document["status"] == "REVIEW":
        reference = review_reference(identity.tenant, document)
        if reference is not None:
            response.headers["X-DA-Review-Ref"] = reference
    return document


@router.post("/{decision_id}/evaluate")
def evaluate(
    request: Request,
    response: Response,
    decision_id: str,
    identity: Identity = Depends(get_identity),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    require(request, identity, Permission.DECISION_EVALUATE)
    key = require_idempotency_key(idempotency_key)
    document = _repository(request).get_decision(identity.tenant, decision_id)
    if document is None:
        raise ApiError(404, "NOT_FOUND")
    if document["status"] in {"APPROVED", "BLOCKED"}:
        raise ApiError(409, "CONFLICT", {"reason_code": "TERMINAL_DECISION_IMMUTABLE"})
    digest, replay = _operation(request, identity, key, f"decision:evaluate:{decision_id}", {})
    if replay:
        response.status_code = replay[0]
        return replay[1]
    before = len(document["audit_events"])
    updated, result = evaluate_decision_file(
        document,
        engine=DecisionAssuranceEngine(
            evidence_registry=request.app.state.evidence_registry,
            tenant_id=identity.tenant.tenant_id,
            generator_id=document["created_by"]["id"],
        ),
    )
    new_events = updated["audit_events"][before:]
    for event in new_events:
        event.update(
            {
                "tenant_id": identity.tenant.tenant_id,
                "correlation_id": request.state.correlation_id,
                "source_channel": "api",
            }
        )
    body: dict[str, Any] = result.report
    operation = f"decision:evaluate:{decision_id}"
    _repository(request).save_result(
        identity.tenant,
        updated,
        body,
        new_events,
        _idempotency_write(identity, key, operation, digest, 200, body),
        expected_document=document,
    )
    return body


@router.post("/{decision_id}/transitions")
def transition(
    request: Request,
    response: Response,
    decision_id: str,
    transition_request: TransitionRequest,
    identity: Identity = Depends(get_identity),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    key = require_idempotency_key(idempotency_key)
    guarded_save = getattr(_repository(request), "save_guarded_approval", None)
    review_ref = request.headers.get("X-DA-Review-Ref")
    if review_ref is not None and (
        transition_request.target != "APPROVED"
        or guarded_save is None
        or not re.fullmatch(r"[a-f0-9]{32}", review_ref)
    ):
        raise ApiError(422, "INVALID_REQUEST")
    if transition_request.target == "APPROVED":
        require(request, identity, Permission.DECISION_APPROVE)
    elif transition_request.target == "BLOCKED":
        require_one_of(
            request,
            identity,
            (Permission.DECISION_VALIDATE, Permission.DECISION_APPROVE),
        )
    else:
        require(request, identity, Permission.DECISION_VALIDATE)
    document = _repository(request).get_decision(identity.tenant, decision_id)
    if document is None:
        raise ApiError(404, "NOT_FOUND")
    is_approval_action = transition_request.target == "APPROVED" or (
        transition_request.target == "BLOCKED" and document["status"] == "REVIEW"
    )
    permission = Permission.DECISION_APPROVE if is_approval_action else Permission.DECISION_VALIDATE
    if transition_request.target == "BLOCKED":
        require(request, identity, permission)
    if transition_request.target == "APPROVED" and (
        identity.kind is not ActorKind.HUMAN or Role.APPROVER not in identity.roles
    ):
        raise ApiError(403, "FORBIDDEN", {"reason_code": "HUMAN_APPROVER_REQUIRED"})
    expected_document = copy.deepcopy(document)
    operation = f"decision:transition:{decision_id}:{transition_request.target}"
    transition_data = transition_request.model_dump()
    if review_ref is not None:
        transition_data["review_ref"] = review_ref
    digest, replay = _operation(request, identity, key, operation, transition_data)
    if replay:
        response.status_code = replay[0]
        return replay[1]
    if (
        transition_request.target == "APPROVED"
        and document["status"] == "REVIEW"
        and identity.kind is ActorKind.HUMAN
    ):
        document = copy.deepcopy(document)
        approver = _actor(identity, Permission.DECISION_APPROVE)
        decided_at = datetime.now(timezone.utc).isoformat()
        action = document["canonical_action"]
        action_digest = action["canonical_digest"] if action is not None else None
        for requirement in document["review_requirements"]:
            if not requirement["mandatory"] or requirement["required_role"] != "APPROVER":
                continue
            document["approvals"].append(
                bind_approval(
                    document,
                    {
                        "requirement_ref": requirement["id"],
                        "approver": approver,
                        "decision": "APPROVE",
                        "decided_at": decided_at,
                        "action_digest": action_digest,
                        "nonce": secrets.token_urlsafe(32),
                    },
                )
            )
            requirement["satisfied"] = True
    try:
        updated = TransitionPolicy().transition(
            document, transition_request.target, _actor(identity, permission)
        )
    except TransitionRejected as error:
        raise ApiError(409, "CONFLICT", {"reason_codes": error.reason_codes}) from error
    except ValueError as error:
        raise ApiError(409, "CONFLICT", {"reason_codes": ["INVALID_APPROVAL_BINDING"]}) from error
    event = updated["audit_events"][-1]
    event.update(
        {
            "tenant_id": identity.tenant.tenant_id,
            "correlation_id": request.state.correlation_id,
            "source_channel": "api",
        }
    )
    event["reason_codes"].append("DECISION_SNAPSHOT_BOUND_V1")
    # Hashes bind content; authentication + policy + atomic commit provide authority.
    event["payload_hash"] = payload_hash(
        {
            "tenant_id": identity.tenant.tenant_id,
            "after_document_hash": payload_hash(
                {**updated, "audit_events": updated["audit_events"][:-1]}
            ),
            "from": expected_document["status"],
            "to": transition_request.target,
            "actor": event["actor"],
        }
    )
    idempotency = _idempotency_write(identity, key, operation, digest, 200, updated)
    if review_ref is not None:
        assert guarded_save is not None
        guarded_save(
            identity.tenant,
            updated,
            [event],
            idempotency,
            review_ref=review_ref,
            expected_document=expected_document,
        )
    else:
        _repository(request).save_result(
            identity.tenant,
            updated,
            None,
            [event],
            idempotency,
            expected_document=expected_document,
        )
    if is_approval_action and request.app.state.metrics is not None:
        request.app.state.metrics.increment(
            "pilot_approval_total", labels={"status": transition_request.target.lower()}
        )
    if request.app.state.assurance_outcomes is not None:
        request.app.state.assurance_outcomes.record(transition_request.target)
    return updated


@router.get("/{decision_id}/report")
def get_report(
    request: Request, decision_id: str, identity: Identity = Depends(get_identity)
) -> dict[str, Any]:
    require(request, identity, Permission.REPORT_READ)
    report = _repository(request).get_report(identity.tenant, decision_id)
    if report is None:
        raise ApiError(404, "NOT_FOUND")
    return report


@router.get("/{decision_id}/audit", response_model=AuditPage)
def get_audit(
    request: Request,
    decision_id: str,
    identity: Identity = Depends(get_identity),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    require(request, identity, Permission.AUDIT_READ)
    if _repository(request).get_decision(identity.tenant, decision_id) is None:
        raise ApiError(404, "NOT_FOUND")
    return {
        "items": _repository(request).list_audit(
            identity.tenant, decision_id, limit=limit, offset=offset
        ),
        "limit": limit,
        "offset": offset,
    }
