"""F3 and F4 through the DA request handler, evaluator, repository and PostgreSQL."""

import itertools
import json
import os
import secrets
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from decision_assurance.api.app import create_app
from decision_assurance.audit import payload_hash
from decision_assurance.identity import ActorKind, Identity, Role, StaticTokenAuthenticator
from decision_assurance.persistence.postgresql import (
    PostgresConnectionProvider,
    PostgresMigrationRunner,
    PostgresSettings,
)
from decision_assurance.production.contracts import SecretValue
from decision_assurance.repositories.guarded_postgresql import (
    GuardedPostgresDecisionRepository,
    SourceVerification,
)
from decision_assurance.tenancy import TenantContext

pytestmark = pytest.mark.postgresql
ROOT = Path(__file__).parents[2]
COUNT = itertools.count(1)
CASE = "GUARDED-1"


def trace(event, **details):
    print(json.dumps({"event": event, **details}, default=str), flush=True)


@contextmanager
def isolated_postgres():
    if "DA_PG16_BIN" in os.environ:
        from cluster import temporary_cluster

        with (
            tempfile.TemporaryDirectory(
                dir=os.environ["DA_PG16_SCRATCH"], prefix="da-http-"
            ) as directory,
            temporary_cluster(os.environ["DA_PG16_BIN"], directory) as cfg,
        ):
            yield cfg
        return
    if os.environ.get("GITHUB_ACTIONS") != "true" or not os.getenv("DA_TEST_POSTGRES_DSN"):
        pytest.skip(
            "Explicit isolated PostgreSQL 16 binaries or the GitHub CI service are required"
        )
    settings = conninfo_to_dict(os.environ["DA_TEST_POSTGRES_DSN"])
    assert settings.get("host") in {"localhost", "127.0.0.1", "::1"}
    database = "da_guard_ci_" + secrets.token_hex(8)
    with psycopg.connect(**settings, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            yield {**settings, "dbname": database}
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


@pytest.fixture(scope="session")
def pg():
    with isolated_postgres() as cfg:
        owner_settings = PostgresSettings(SecretValue(make_conninfo(**cfg)))
        with psycopg.connect(**cfg) as owner:
            owner.execute((ROOT / "migrations/postgresql/roles.sql").read_text())
        PostgresMigrationRunner(owner_settings, ROOT / "migrations/postgresql").migrate()
        providers = {}
        with psycopg.connect(**cfg) as owner:
            owner.execute("""
                    CREATE ROLE decision_assurance_guard_approver NOLOGIN;
                    CREATE ROLE decision_assurance_guard_verifier NOLOGIN;
                    GRANT TRIGGER, REFERENCES, SELECT ON decisions TO decision_assurance_migration
                """)
            owner.execute(
                sql.SQL("GRANT CREATE ON DATABASE {} TO decision_assurance_migration").format(
                    sql.Identifier(cfg["dbname"])
                )
            )
            owner.execute("SET LOCAL ROLE decision_assurance_migration")
            owner.execute((ROOT / "migrations/isolated/guarded_decision_write.sql").read_text())
            owner.execute("RESET ROLE")
            owner.execute((Path(__file__).with_name("guarded_pg16_test_hooks.sql")).read_text())
            for name in ("app", "approver", "verifier"):
                user = f"da_http_{name}"
                password = secrets.token_urlsafe(28)
                owner.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(user), sql.Literal(password)
                    )
                )
                owner.execute(
                    sql.SQL("GRANT decision_assurance_application TO {}").format(
                        sql.Identifier(user)
                    )
                )
                if name != "app":
                    owner.execute(
                        sql.SQL("GRANT {} TO {}").format(
                            sql.Identifier(f"decision_assurance_guard_{name}"),
                            sql.Identifier(user),
                        )
                    )
                lock_timeout = 12000 if name == "verifier" else 8000
                params = {
                    **cfg,
                    "user": user,
                    "password": password,
                    "application_name": user,
                    "options": f"-c statement_timeout=18000 -c lock_timeout={lock_timeout}",
                }
                providers[name] = PostgresConnectionProvider(
                    PostgresSettings(SecretValue(make_conninfo(**params)))
                )
            values = {
                key: owner.execute(sql.SQL("SHOW {}").format(sql.Identifier(key))).fetchone()[0]
                for key in ("server_version", "fsync", "synchronous_commit")
            }
            assert (
                values["server_version"].startswith("16.")
                and values["fsync"] == values["synchronous_commit"] == "on"
            )
            trace("postgresql_profile", **values)
        repository = GuardedPostgresDecisionRepository(
            providers["app"], providers["approver"], providers["verifier"]
        )
        yield cfg, providers, repository


@pytest.fixture
def observer(pg):
    with psycopg.connect(**pg[0], autocommit=True) as conn:
        yield conn


def now(observer):
    return observer.execute("SELECT clock_timestamp()").fetchone()[0]


def headers(token, operation):
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": operation}


@dataclass(frozen=True)
class Case:
    client: TestClient
    tenant: TenantContext
    id: str
    ref: str
    valid_from: object
    valid_until: object

    @property
    def path(self):
        return f"/v1/decisions/{self.id}"

    def approve(self, key="approve", include_ref=True):
        request_headers = headers("approver", key)
        if include_ref:
            request_headers["X-DA-Review-Ref"] = self.ref
        result = self.client.post(
            f"{self.path}/transitions", headers=request_headers, json={"target": "APPROVED"}
        )
        trace(
            "http",
            tenant=self.tenant.tenant_id,
            case=self.id,
            status=result.status_code,
            reasons=result.json().get("details"),
            request=key,
        )
        return result


def prepare(
    pg, observer, lifetime=45, *, tenant=None, case_id=CASE, verifier_id="independent-verifier"
):
    repo = pg[2]
    tenant = tenant or TenantContext(f"tenant-{next(COUNT)}")
    identities = {
        "generator": Identity("generator", tenant, Role.GENERATOR, ActorKind.HUMAN),
        "validator": Identity("validator", tenant, Role.VALIDATOR, ActorKind.HUMAN),
        "approver": Identity("approver", tenant, Role.APPROVER, ActorKind.HUMAN),
    }
    client = TestClient(
        create_app(repo, StaticTokenAuthenticator(identities), evidence_registry=repo)
    )
    body = json.loads((ROOT / "examples/decision-cases/low-risk-pass.json").read_bytes())
    body["decision_id"] = case_id
    body["created_by"] = {"id": "generator", "role": "GENERATOR", "kind": "HUMAN"}
    evidence = {**body["evidence"][0], "status": "UNVERIFIED", "content_hash": "sha256:" + "a" * 64}
    body["evidence"] = [
        evidence,
        {**evidence, "id": "EVIDENCE-2", "content_hash": "sha256:" + "b" * 64},
    ]
    start = now(observer) - timedelta(seconds=30)
    end = now(observer) + timedelta(seconds=lifetime)
    created = client.post(
        "/v1/decisions", headers=headers("generator", f"create-{case_id}"), json=body
    )
    assert created.status_code == 201, created.text
    repo.materialize(
        tenant,
        created.json(),
        "sha256:" + "c" * 64,
        verifier_id,
        [
            SourceVerification(body["evidence"][0]["id"], f"{case_id}-proof-1", start, end),
            SourceVerification(
                "EVIDENCE-2",
                f"{case_id}-proof-2",
                start - timedelta(days=1),
                end + timedelta(days=1),
            ),
        ],
        "materialize-test",
    )
    path = f"/v1/decisions/{case_id}"
    evaluated = client.post(f"{path}/evaluate", headers=headers("validator", f"eval-{case_id}"))
    assert evaluated.status_code == 200 and evaluated.json()["outcome"] == "PASS", evaluated.text
    for target in ("VALIDATION", "REVIEW"):
        transition = client.post(
            f"{path}/transitions",
            headers=headers("validator", f"{target}-{case_id}"),
            json={"target": target},
        )
        assert transition.status_code == 200, transition.text
    review = client.get(path, headers=headers("approver", "read"))
    ref = review.headers["X-DA-Review-Ref"]
    trace(
        "review", tenant=tenant.tenant_id, case=case_id, ref=ref, verified_at=start, valid_until=end
    )
    return Case(client, tenant, case_id, ref, start, end)


def state(observer, case, approved, *, extra_cache_rows=0):
    t, c = case.tenant.tenant_id, case.id
    saved = observer.execute(
        """
        SELECT d.document_json->>'status', jsonb_array_length(d.document_json->'approvals'),
            (SELECT count(*) FROM decision_assurance_guard.approval_intents i
                WHERE i.tenant_id=d.tenant_id AND i.decision_id=d.decision_id),
            (SELECT count(*) FROM audit_events a WHERE a.tenant_id=d.tenant_id AND a.decision_id=d.decision_id
                AND a.event_json->>'to_status'='APPROVED'),
            (SELECT count(*) FROM idempotency a WHERE a.tenant_id=d.tenant_id
                AND a.operation='decision:transition:'||d.decision_id||':APPROVED')
        FROM decisions d WHERE d.tenant_id=%s AND d.decision_id=%s
    """,
        (t, c),
    ).fetchone()
    expected = (
        ("APPROVED", 1, 1, 1, 1 + extra_cache_rows)
        if approved
        else ("REVIEW", 0, 0, 0, extra_cache_rows)
    )
    assert saved == expected
    receipt = observer.execute(
        """
        SELECT checked_at, revision, review_ref, proofs FROM decision_assurance_guard.approval_receipts
        WHERE tenant_id=%s AND decision_id=%s
    """,
        (t, c),
    ).fetchone()
    if approved:
        assert receipt[2] == case.ref and len(receipt[3]) == 2
        assert {proof["verification_id"] for proof in receipt[3]} == {
            f"{c}-proof-1",
            f"{c}-proof-2",
        }
    else:
        assert receipt is None
    trace("persisted", tenant=t, case=c, snapshot=saved, receipt=receipt)
    return receipt


def rejected(response, code):
    assert response.status_code == 409 and response.json()["details"]["reason_code"] == code, (
        response.text
    )


def wait(predicate, label):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.012)
    pytest.fail(f"Synchronization not observed: {label}")


def blocked(observer, user, blocking_pid):
    found = wait(
        lambda: observer.execute(
            "SELECT pid FROM pg_stat_activity WHERE usename=%s AND %s=ANY(pg_blocking_pids(pid))",
            (f"da_http_{user}", blocking_pid),
        ).fetchone(),
        f"{user} waiting for pid {blocking_pid}",
    )
    trace("lock_wait", blocked_pid=found[0], blocking_pid=blocking_pid)
    return found[0]


def expires(observer, case):
    reached = wait(
        lambda: ts if (ts := now(observer)) >= case.valid_until else None, "DB evidence expiry"
    )
    trace("expiry", db_time=reached, valid_until=case.valid_until)


def setup_barrier(observer, blocker, case, phase):
    key = 740000 + next(COUNT)
    observer.execute(
        "INSERT INTO guard_test.controls VALUES (%s,%s,%s)", (case.tenant.tenant_id, phase, key)
    )
    blocker.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (key,))


def current(pg, case):
    repo = pg[2]
    try:
        with pg[1]["app"].tenant_connection(case.tenant) as connection:
            document = repo._current_document(connection, case.tenant, case.id)
            connection.execute(
                "SELECT decision_assurance_guard.check_evidence(%s,%s,%s,%s)",
                (
                    case.tenant.tenant_id,
                    case.id,
                    psycopg.types.json.Jsonb(document),
                    repo._db_now(connection),
                ),
            )
    except psycopg.errors.CheckViolation:
        return False
    return True


def revoke(pg, case, scope="case"):
    return pg[2].revoke(
        case.tenant,
        case.id,
        scope=scope,
        actor_id="independent-verifier",
        correlation_id="revoke-test",
    )


def revoked_state(observer, case, scope, committed):
    t, c = case.tenant.tenant_id, case.id
    events = observer.execute(
        "SELECT count(*) FROM audit_events WHERE tenant_id=%s AND decision_id=%s "
        "AND event_json->>'event_type'='evidence.revoked'",
        (t, c),
    ).fetchone()[0]
    authority = observer.execute(
        "SELECT revision, source_revoked, verifier_revoked FROM decision_assurance_guard.authority "
        "WHERE tenant_id=%s",
        (t,),
    ).fetchone()
    proof_revoked = observer.execute(
        "SELECT bool_or(revoked) FROM decision_assurance_guard.verifications "
        "WHERE tenant_id=%s AND decision_id=%s",
        (t, c),
    ).fetchone()[0]
    assert events == int(committed)
    assert proof_revoked is (committed and scope == "case")
    assert authority == (
        int(committed and scope != "case"),
        committed and scope == "source",
        committed and scope == "verifier",
    )
    trace("revocation", tenant=t, case=c, scope=scope, events=events, authority=authority)


def test_f3_1_time_boundaries(pg, observer):
    microsecond = timedelta(microseconds=1)
    for point, pass_it in (
        ("before_start", False),
        ("start", True),
        ("before_end", True),
        ("end", False),
        ("after_end", False),
    ):
        case = prepare(pg, observer)
        t_guard = {
            "before_start": case.valid_from - microsecond,
            "start": case.valid_from,
            "before_end": case.valid_until - microsecond,
            "end": case.valid_until,
            "after_end": case.valid_until + microsecond,
        }[point]
        observer.execute(
            "INSERT INTO guard_test.clock VALUES (%s,%s)", (case.tenant.tenant_id, t_guard)
        )
        response = case.approve()
        if pass_it:
            assert response.status_code == 200
            assert state(observer, case, True)[0] == t_guard
        else:
            rejected(response, "DA_EVIDENCE_OUTSIDE_WINDOW")
            state(observer, case, False)
        trace("boundary", point=point, t_guard=t_guard, passed=pass_it)


def test_f3_2_expiry_during_case_lock(pg, observer):
    case = prepare(pg, observer, lifetime=4)
    with ThreadPoolExecutor() as pool, psycopg.connect(**pg[0]) as blocker:
        blocker.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"{case.tenant.tenant_id}\x1f{case.id}",),
        )
        approval = pool.submit(case.approve)
        blocked(observer, "approver", blocker.info.backend_pid)
        expires(observer, case)
        blocker.commit()
        rejected(approval.result(timeout=12), "DA_EVIDENCE_OUTSIDE_WINDOW")
    state(observer, case, False)


def test_f3_3_expiry_before_commit(pg, observer):
    case = prepare(pg, observer, lifetime=4)
    with ThreadPoolExecutor() as pool, psycopg.connect(**pg[0]) as blocker:
        setup_barrier(observer, blocker, case, "before")
        approval = pool.submit(case.approve)
        blocked(observer, "approver", blocker.info.backend_pid)
        state(observer, case, False)
        expires(observer, case)
        blocker.commit()
        rejected(approval.result(timeout=12), "DA_EVIDENCE_OUTSIDE_WINDOW")
    state(observer, case, False)
    control = prepare(pg, observer)
    assert control.approve().status_code == 200
    assert control.valid_from <= state(observer, control, True)[0] < control.valid_until


def test_f3_4_expiry_after_guard(pg, observer):
    case = prepare(pg, observer, lifetime=4)
    with ThreadPoolExecutor() as pool, psycopg.connect(**pg[0]) as blocker:
        setup_barrier(observer, blocker, case, "after")
        approval = pool.submit(case.approve)
        blocked(observer, "approver", blocker.info.backend_pid)
        assert now(observer) < case.valid_until
        state(observer, case, False)
        expires(observer, case)
        blocker.commit()
        assert approval.result(timeout=12).status_code == 200
    assert state(observer, case, True)[0] < case.valid_until
    assert not current(pg, case)


def test_f3_5_prechecking_is_rejected(pg, observer):
    for phase in ("immediate_pending", "immediate_mode"):
        case = prepare(pg, observer)
        observer.execute(
            "INSERT INTO guard_test.controls VALUES (%s,%s,0)", (case.tenant.tenant_id, phase)
        )
        rejected(case.approve(), "DA_GUARD_COMMIT_REQUIRED")
        state(observer, case, False)
    control = prepare(pg, observer)
    rejected(control.approve(include_ref=False), "DA_GUARD_REVIEW_REQUIRED")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with pg[1]["app"].tenant_connection(control.tenant) as ordinary:
            ordinary.execute(
                "INSERT INTO decision_assurance_guard.approval_intents "
                "(tenant_id,decision_id,review_ref) VALUES (%s,%s,%s)",
                (control.tenant.tenant_id, control.id, control.ref),
            )
    state(observer, control, False)
    assert control.approve().status_code == 200
    state(observer, control, True)


def revoke_first(pg, observer, case, scope, rollback=False, timeout=False):
    with ThreadPoolExecutor() as pool, psycopg.connect(**pg[0]) as blocker:
        setup_barrier(observer, blocker, case, "revoke")
        if rollback:
            observer.execute(
                "INSERT INTO guard_test.controls VALUES (%s,'rollback',0)", (case.tenant.tenant_id,)
            )
        revocation = pool.submit(revoke, pg, case, scope)
        revoker_pid = blocked(observer, "verifier", blocker.info.backend_pid)
        approval = pool.submit(case.approve)
        blocked(observer, "approver", revoker_pid)
        if timeout:
            rejected(approval.result(timeout=12), "DA_GUARD_CONCURRENT_WRITE")
            state(observer, case, False)
        blocker.commit()
        if rollback:
            with pytest.raises(psycopg.Error, match="TEST_REVOCATION_ROLLBACK"):
                revocation.result(timeout=12)
            assert approval.result(timeout=12).status_code == 200
        else:
            revocation.result(timeout=12)
            if not timeout:
                rejected(approval.result(timeout=12), "DA_EVIDENCE_REVOKED")
    state(observer, case, rollback)
    revoked_state(observer, case, scope, not rollback)


def approve_first(pg, observer, case, scope):
    with ThreadPoolExecutor() as pool, psycopg.connect(**pg[0]) as blocker:
        setup_barrier(observer, blocker, case, "after")
        approval = pool.submit(case.approve)
        approver_pid = blocked(observer, "approver", blocker.info.backend_pid)
        revocation = pool.submit(revoke, pg, case, scope)
        blocked(observer, "verifier", approver_pid)
        blocker.commit()
        assert approval.result(timeout=12).status_code == 200
        revocation.result(timeout=12)
    receipt = state(observer, case, True)
    assert not current(pg, case)
    revoked_state(observer, case, scope, True)
    assert case.approve().status_code == 200
    assert state(observer, case, True) == receipt


def test_f4_1_case_revocation_commits_first(pg, observer):
    revoke_first(pg, observer, prepare(pg, observer), "case")


def test_f4_2_approval_commits_first(pg, observer):
    approve_first(pg, observer, prepare(pg, observer), "case")


def test_f4_3_revocation_rolls_back(pg, observer):
    case = prepare(pg, observer)
    revoke_first(pg, observer, case, "case", rollback=True)
    assert current(pg, case)


def test_f4_4_tenant_revocation_both_orders(pg, observer):
    for scope in ("source", "verifier"):
        for operation in (revoke_first, approve_first):
            case = prepare(pg, observer)
            other_in_tenant = prepare(pg, observer, tenant=case.tenant, case_id="GUARDED-2")
            other_tenant = prepare(pg, observer, case_id="GUARDED-2")
            operation(pg, observer, case, scope)
            rejected(other_in_tenant.approve(), "DA_EVIDENCE_REVOKED")
            state(observer, other_in_tenant, False)
            assert other_tenant.approve().status_code == 200
            assert state(observer, other_tenant, True)[1] == 0
            with pg[1]["app"].tenant_connection(other_tenant.tenant) as connection:
                assert (
                    connection.execute(
                        "SELECT count(*) AS n FROM decision_assurance_guard.bound_cases WHERE tenant_id=%s",
                        (case.tenant.tenant_id,),
                    ).fetchone()["n"]
                    == 0
                )


def test_f4_5_lock_timeout_then_revoked(pg, observer):
    case = prepare(pg, observer)
    revoke_first(pg, observer, case, "case", timeout=True)
    rejected(case.approve(key="explicit-retry"), "DA_EVIDENCE_REVOKED")
    state(observer, case, False)


def test_guard_rejects_missing_or_mismatched_tenant_at_commit(pg, observer):
    for phase in ("tenant_missing", "tenant_mismatch"):
        case = prepare(pg, observer)
        tenant = case.tenant.tenant_id
        observer.execute("INSERT INTO guard_test.controls VALUES (%s,%s,0)", (tenant, phase))
        rejected(case.approve(), "DA_GUARD_TENANT_MISMATCH")
        state(observer, case, False)
        observer.execute(
            "DELETE FROM guard_test.controls WHERE tenant_id=%s AND phase=%s", (tenant, phase)
        )
        assert case.approve().status_code == 200
        state(observer, case, True)


def test_guard_rejects_approval_by_source_verifier(pg, observer):
    case = prepare(pg, observer, verifier_id="approver")
    rejected(case.approve(), "DA_GUARD_APPROVER_IS_VERIFIER")
    state(observer, case, False)


def test_guard_requires_committed_receipt_for_replay(pg, observer):
    case = prepare(pg, observer)
    tenant = case.tenant.tenant_id
    operation = f"decision:transition:{case.id}:APPROVED"
    digest = payload_hash({"target": "APPROVED", "review_ref": case.ref})
    # A legacy cache row is not a guarded approval receipt.
    pg[2].store_idempotency(case.tenant, "approver", operation, "cache-only", digest, 200, {})
    rejected(case.approve(key="cache-only"), "DA_GUARD_REPLAY_UNPROVEN")
    state(observer, case, False, extra_cache_rows=1)

    approved = case.approve()
    assert approved.status_code == 200
    receipt = state(observer, case, True, extra_cache_rows=1)
    observer.execute(
        "UPDATE idempotency SET response_json='{}' WHERE tenant_id=%s AND operation=%s AND idempotency_key='approve'",
        (tenant, operation),
    )
    assert case.approve().json() == approved.json()
    assert state(observer, case, True, extra_cache_rows=1) == receipt
    rejected(case.approve(key="cache-only"), "DA_GUARD_REPLAY_UNPROVEN")
    mismatch = replace(case, ref="0" * 32).approve()
    rejected(mismatch, "IDEMPOTENCY_KEY_REUSED")


def test_guard_rejects_foreign_review_reference(pg, observer):
    first = prepare(pg, observer)
    second = prepare(pg, observer)
    assert first.id == second.id and first.tenant != second.tenant
    rejected(replace(first, ref=second.ref).approve(), "DA_GUARD_REVIEW_CHANGED")
    state(observer, first, False)
    state(observer, second, False)
    assert second.approve().status_code == 200
    state(observer, second, True)
