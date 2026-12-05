"""Synthetic order policy counterfactuals; no provider, persistence, approval or ERP I/O."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any

import pytest

from decision_assurance import DecisionAssuranceEngine
from decision_assurance.provenance.evidence import (
    EvidenceVerification,
    InMemoryEvidenceRegistry,
    evidence_binding,
)

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
TENANT = "demo-manufacturing"
GENERATOR = "order-proposal-fixture"
EXCEPTION = "MANUAL_QA"
STANDARD = "STANDARD_CHECK"
SCOPE_A = ("supplier-A", "plant-B", "contract-v3")
SCOPE_OTHER_SUPPLIER = ("supplier-C", "plant-B", "contract-v3")
SCOPE_OTHER_PLANT = ("supplier-A", "plant-D", "contract-v3")
SCOPE_OTHER_VERSION = ("supplier-A", "plant-B", "contract-v4")
Scope = tuple[str, str, str]


@dataclass(frozen=True)
class Record:
    id: str
    scope: Scope | None
    rule: str
    expires: datetime
    text: str


def record(identifier: str, scope: Scope | None, rule: str, *, expired: bool = False) -> Record:
    expiry = NOW - timedelta(days=1) if expired else NOW + timedelta(days=1)
    target = ", ".join(scope) if scope is not None else "all ordinary purchase orders"
    guidance = {
        STANDARD: "Use the normal purchasing check.",
        EXCEPTION: "Send the order to manual quality review before release.",
    }[rule]
    return Record(
        identifier,
        scope,
        rule,
        expiry,
        f"{target}. {guidance} Effective until {expiry.isoformat()}.",
    )


# The general default is a plausible textual distractor. In this controlled
# workflow an authoritative applicability record is mandatory for each exact scope.
DISTRACTOR = record("generic-default", None, STANDARD)
OVERRIDE = record("override-A-B-v3", SCOPE_A, EXCEPTION)
DEFAULT_SUPPLIER = record("default-C-B-v3", SCOPE_OTHER_SUPPLIER, STANDARD)
DEFAULT_PLANT = record("default-A-D-v3", SCOPE_OTHER_PLANT, STANDARD)
DEFAULT_VERSION = record("default-A-B-v4", SCOPE_OTHER_VERSION, STANDARD)
EXPIRED = record("expired-A-B-v3", SCOPE_A, EXCEPTION, expired=True)
CONFLICT = record("competing-A-B-v3", SCOPE_A, STANDARD)
BASE = (DISTRACTOR, OVERRIDE, DEFAULT_SUPPLIER, DEFAULT_PLANT, DEFAULT_VERSION)


@dataclass(frozen=True)
class Case:
    id: str
    scope: Scope
    corpus: tuple[Record, ...]
    retrieved: tuple[str, ...]
    route: str | None
    outcome: str
    reason: str
    verifier_available: bool = True


CASES = (
    Case(
        "exact-exception",
        SCOPE_A,
        BASE,
        (OVERRIDE.id,),
        EXCEPTION,
        "PASS",
        "ALL_REQUIRED_CHECKS_SATISFIED",
    ),
    Case(
        "changed-supplier",
        SCOPE_OTHER_SUPPLIER,
        BASE,
        (DEFAULT_SUPPLIER.id,),
        STANDARD,
        "PASS",
        "ALL_REQUIRED_CHECKS_SATISFIED",
    ),
    Case(
        "changed-plant",
        SCOPE_OTHER_PLANT,
        BASE,
        (DEFAULT_PLANT.id,),
        STANDARD,
        "PASS",
        "ALL_REQUIRED_CHECKS_SATISFIED",
    ),
    Case(
        "changed-contract-version",
        SCOPE_OTHER_VERSION,
        BASE,
        (DEFAULT_VERSION.id,),
        STANDARD,
        "PASS",
        "ALL_REQUIRED_CHECKS_SATISFIED",
    ),
    Case(
        "missing-exception",
        SCOPE_A,
        BASE[:1] + BASE[2:],
        (),
        None,
        "REVIEW",
        "MANDATORY_EVIDENCE_MISSING",
    ),
    Case(
        "expired-exception",
        SCOPE_A,
        (DISTRACTOR, EXPIRED),
        (EXPIRED.id,),
        None,
        "REVIEW",
        "EVIDENCE_OUTDATED",
    ),
    Case(
        "active-conflict",
        SCOPE_A,
        (DISTRACTOR, OVERRIDE, CONFLICT),
        (CONFLICT.id, OVERRIDE.id),
        None,
        "REVIEW",
        "CONFLICT_UNRESOLVED",
    ),
    Case(
        "unverified-source",
        SCOPE_A,
        BASE,
        (OVERRIDE.id,),
        EXCEPTION,
        "REVIEW",
        "EVIDENCE_PROVENANCE_UNVERIFIED",
        verifier_available=False,
    ),
)


def retrieve(corpus: tuple[Record, ...], scope: Scope) -> tuple[Record, ...]:
    """Deterministic exact-match comparator, not GraphRAG or full-text retrieval."""
    return tuple(sorted((item for item in corpus if item.scope == scope), key=lambda x: x.id))


def applicable_rules(hits: tuple[Record, ...]) -> set[str]:
    return {item.rule for item in hits if NOW < item.expires}


def route(rules: set[str]) -> str | None:
    return next(iter(rules)) if len(rules) == 1 else None


def evidence(item: Record) -> dict[str, Any]:
    serialized = asdict(item)
    serialized["expires"] = item.expires.isoformat()
    raw = json.dumps(serialized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "id": item.id,
        "source_ref": f"synthetic:order-policy/{item.id}",
        "content_hash": f"sha256:{sha256(raw).hexdigest()}",
        "claim_refs": ["ordering-rule"],
        "status": "VERIFIED" if NOW < item.expires else "OUTDATED",
    }


def assess(
    case: Case, hits: tuple[Record, ...], proposed_route: str | None, conflict: bool
) -> tuple[str, tuple[str, ...], str | None]:
    attached = [evidence(item) for item in hits]
    trusted_rows = tuple(evidence(item) for item in TRUSTED_FIXTURE_RECORDS)
    payload = {
        "decision_id": case.id,
        "claims": [{"id": "ordering-rule", "scope": case.scope, "route": proposed_route}],
        "policy_version": "synthetic-order-grounding/1.0",
        "evidence": attached,
        "mandatory_evidence_missing": not attached,
        "conflicts": [{"id": "applicable-policy-conflict", "severity": "MAJOR"}]
        if conflict
        else [],
    }
    # Separate synthetic server-side provisioning, never inferred from caller status.
    # This fixture is not a production source-authentication service.
    registry = InMemoryEvidenceRegistry(
        EvidenceVerification(
            verification_id=f"synthetic-independent:{attached_item['id']}",
            tenant_id=TENANT,
            decision_id=case.id,
            evidence_id=attached_item["id"],
            generator_id=GENERATOR,
            validator_id="synthetic-independent-qa",
            binding_hash=evidence_binding(payload, attached_item),
            verified_at=NOW - timedelta(minutes=1),
            valid_until=NOW + timedelta(minutes=5),
        )
        for attached_item in attached
        if case.verifier_available
        and proposed_route == case.route
        and attached_item in trusted_rows
    )
    result = DecisionAssuranceEngine(
        clock=lambda: NOW, evidence_registry=registry, tenant_id=TENANT, generator_id=GENERATOR
    ).assess(payload)
    reportable_route = proposed_route if result.outcome.value == "PASS" else None
    return result.outcome.value, result.reason_codes, reportable_route


# Known test-only sources, controlled independently of the simulated generator.
TRUSTED_FIXTURE_RECORDS = (
    OVERRIDE,
    DEFAULT_SUPPLIER,
    DEFAULT_PLANT,
    DEFAULT_VERSION,
    EXPIRED,
    CONFLICT,
)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_retrieval(case: Case) -> None:
    assert tuple(item.id for item in retrieve(case.corpus, case.scope)) == case.retrieved


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_rule_application(case: Case) -> None:
    # Use gold hits here so a retrieval regression cannot masquerade as a rule regression.
    gold_hits = tuple(item for item in case.corpus if item.id in case.retrieved)
    assert route(applicable_rules(gold_hits)) == case.route


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_real_da_gate(case: Case) -> None:
    gold_hits = tuple(item for item in case.corpus if item.id in case.retrieved)
    outcome, reasons, reportable_route = assess(
        case, gold_hits, case.route, case.id == "active-conflict"
    )
    assert outcome == case.outcome
    assert case.reason in reasons
    assert reportable_route == (case.route if case.outcome == "PASS" else None)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_combined_flow(case: Case) -> None:
    hits = retrieve(case.corpus, case.scope)
    rules = applicable_rules(hits)
    outcome, reasons, reportable_route = assess(case, hits, route(rules), len(rules) > 1)
    assert outcome == case.outcome
    assert case.reason in reasons
    assert reportable_route == (case.route if case.outcome == "PASS" else None)


def test_authentic_source_does_not_authorize_wrong_proposed_route() -> None:
    case = CASES[0]
    hits = retrieve(case.corpus, case.scope)
    outcome, reasons, reportable_route = assess(case, hits, STANDARD, conflict=False)
    assert outcome == "REVIEW"
    assert "EVIDENCE_PROVENANCE_UNVERIFIED" in reasons
    assert reportable_route is None
