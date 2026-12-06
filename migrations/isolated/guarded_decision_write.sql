-- Explicitly installed in the isolated DA PostgreSQL profile only.
CREATE SCHEMA decision_assurance_guard;
REVOKE ALL ON SCHEMA decision_assurance_guard FROM PUBLIC;
GRANT USAGE ON SCHEMA decision_assurance_guard TO decision_assurance_application,
    decision_assurance_guard_approver, decision_assurance_guard_verifier;
SET LOCAL search_path = decision_assurance_guard, pg_catalog, public, pg_temp;

CREATE TABLE authority (
    tenant_id text PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 0,
    source_revoked boolean NOT NULL DEFAULT false,
    verifier_revoked boolean NOT NULL DEFAULT false
);
CREATE TABLE bound_cases (
    tenant_id text REFERENCES authority,
    decision_id text,
    context_digest text NOT NULL,
    PRIMARY KEY (tenant_id, decision_id),
    FOREIGN KEY (tenant_id, decision_id) REFERENCES public.decisions
);
CREATE TABLE verifications (
    tenant_id text,
    decision_id text,
    evidence_id text,
    verification_id text NOT NULL,
    generator_id text NOT NULL,
    validator_id text NOT NULL CHECK (validator_id <> generator_id),
    binding_hash text NOT NULL,
    verified_at timestamptz NOT NULL,
    valid_until timestamptz NOT NULL,
    revoked boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, decision_id, evidence_id),
    UNIQUE (tenant_id, verification_id),
    FOREIGN KEY (tenant_id, decision_id) REFERENCES bound_cases,
    CHECK (verified_at < valid_until)
);
CREATE TABLE reviews (
    tenant_id text,
    decision_id text,
    review_ref text,
    document_json jsonb NOT NULL,
    revision bigint NOT NULL,
    PRIMARY KEY (tenant_id, decision_id, review_ref),
    FOREIGN KEY (tenant_id, decision_id) REFERENCES bound_cases
);
CREATE TABLE approval_intents (
    tenant_id text,
    decision_id text,
    review_ref text NOT NULL,
    actor_id text NOT NULL,
    request_key text NOT NULL,
    request_hash text NOT NULL,
    transaction_id xid8 NOT NULL DEFAULT pg_current_xact_id(),
    PRIMARY KEY (tenant_id, decision_id),
    FOREIGN KEY (tenant_id, decision_id, review_ref) REFERENCES reviews
);
CREATE TABLE approval_receipts (
    tenant_id text,
    decision_id text,
    review_ref text NOT NULL,
    checked_at timestamptz NOT NULL,
    revision bigint NOT NULL,
    proofs jsonb NOT NULL,
    PRIMARY KEY (tenant_id, decision_id),
    FOREIGN KEY (tenant_id, decision_id, review_ref) REFERENCES reviews
);

DO $policies$
DECLARE table_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'authority', 'bound_cases', 'verifications', 'reviews', 'approval_intents', 'approval_receipts'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', table_name);
        EXECUTE format(
            'CREATE POLICY tenant_scope ON %I USING (
                tenant_id = nullif(current_setting(''decision_assurance.tenant_id'', true), '''')
             ) WITH CHECK (
                tenant_id = nullif(current_setting(''decision_assurance.tenant_id'', true), '''')
             )', table_name
        );
    END LOOP;
END
$policies$;

GRANT SELECT ON authority, bound_cases, verifications, reviews, approval_receipts
    TO decision_assurance_application;
GRANT INSERT ON reviews TO decision_assurance_application;
GRANT SELECT, INSERT ON approval_intents TO decision_assurance_guard_approver;
GRANT INSERT ON authority, bound_cases, verifications TO decision_assurance_guard_verifier;
GRANT UPDATE (revision, source_revoked, verifier_revoked) ON authority
    TO decision_assurance_guard_verifier;
GRANT UPDATE (revoked) ON verifications TO decision_assurance_guard_verifier;

CREATE FUNCTION lock_tenant(t text, exclusive boolean DEFAULT false) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, decision_assurance_guard, pg_temp AS $$
BEGIN
    IF t IS DISTINCT FROM nullif(current_setting('decision_assurance.tenant_id', true), '') THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'DA_GUARD_TENANT_MISMATCH';
    END IF;
    IF exclusive THEN
        PERFORM pg_advisory_xact_lock(hashtextextended('da-guard:' || t, 0));
    ELSE
        PERFORM pg_advisory_xact_lock_shared(hashtextextended('da-guard:' || t, 0));
    END IF;
END
$$;

CREATE FUNCTION guard_clock() RETURNS timestamptz
LANGUAGE sql VOLATILE SET search_path = pg_catalog AS $$ SELECT clock_timestamp() $$;

CREATE FUNCTION check_evidence(t text, c text, document jsonb, at_time timestamptz)
RETURNS jsonb LANGUAGE plpgsql SET search_path = pg_catalog, decision_assurance_guard, pg_temp AS $$
DECLARE proofs jsonb;
BEGIN
    IF NOT EXISTS (SELECT FROM authority WHERE tenant_id = t) THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_AUTHORITY_MISSING';
    END IF;
    IF EXISTS (SELECT FROM authority WHERE tenant_id = t AND (source_revoked OR verifier_revoked))
        OR EXISTS (SELECT FROM verifications WHERE tenant_id = t AND decision_id = c AND revoked)
    THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_EVIDENCE_REVOKED';
    END IF;
    IF jsonb_array_length(document->'evidence') = 0 OR EXISTS (
        SELECT FROM jsonb_array_elements(document->'evidence') AS item
        LEFT JOIN verifications v ON v.tenant_id = t AND v.decision_id = c
            AND v.evidence_id = item->>'id'
        WHERE item->>'status' IS DISTINCT FROM 'VERIFIED'
            OR v.verification_id IS NULL OR v.verified_at > at_time OR at_time >= v.valid_until
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_EVIDENCE_OUTSIDE_WINDOW';
    END IF;
    SELECT jsonb_agg(jsonb_build_object('evidence_id', evidence_id,
                    'verification_id', verification_id, 'binding_hash', binding_hash)
                    ORDER BY evidence_id)
        INTO proofs FROM verifications WHERE tenant_id = t AND decision_id = c;
    IF jsonb_array_length(proofs) IS DISTINCT FROM jsonb_array_length(document->'evidence') THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_EVIDENCE_SET_CHANGED';
    END IF;
    RETURN proofs;
END
$$;

CREATE FUNCTION guard_mutation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, decision_assurance_guard, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM bound_cases WHERE tenant_id = OLD.tenant_id AND decision_id = OLD.decision_id) THEN
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' OR OLD.document_json->>'status' = 'APPROVED'
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.decision_id IS DISTINCT FROM OLD.decision_id
    THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_IMMUTABLE_CASE';
    END IF;
    IF NEW.document_json->'evidence' IS DISTINCT FROM OLD.document_json->'evidence'
        AND NOT pg_has_role(session_user, 'decision_assurance_guard_verifier', 'MEMBER')
    THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'DA_GUARD_VERIFIER_REQUIRED';
    END IF;
    IF NEW.document_json->>'status' = 'APPROVED' AND (
        OLD.document_json->>'status' IS DISTINCT FROM 'REVIEW'
        OR NOT pg_has_role(session_user, 'decision_assurance_guard_approver', 'MEMBER')
        OR jsonb_array_length(NEW.document_json->'approvals')
             <= jsonb_array_length(OLD.document_json->'approvals')
        OR (NEW.document_json - ARRAY['status','updated_at','current_owner','approvals','review_requirements','audit_events'])
             IS DISTINCT FROM
           (OLD.document_json - ARRAY['status','updated_at','current_owner','approvals','review_requirements','audit_events'])
        OR NOT EXISTS (
            SELECT FROM approval_intents i JOIN reviews r USING (tenant_id, decision_id, review_ref)
            WHERE i.tenant_id = OLD.tenant_id AND i.decision_id = OLD.decision_id
                AND i.transaction_id = pg_current_xact_id() AND r.document_json = OLD.document_json
        )
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_REVIEW_REQUIRED';
    END IF;
    RETURN NEW;
END
$$;

CREATE FUNCTION guard_revocation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, decision_assurance_guard, pg_temp AS $$
BEGIN
    IF TG_TABLE_NAME = 'authority' THEN
        PERFORM lock_tenant(OLD.tenant_id, true);
        IF (OLD.source_revoked AND NOT NEW.source_revoked)
            OR (OLD.verifier_revoked AND NOT NEW.verifier_revoked)
            OR NEW.revision <> OLD.revision + 1 THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_INVALID_REVOCATION';
        END IF;
    ELSE
        PERFORM lock_tenant(OLD.tenant_id);
        PERFORM pg_advisory_xact_lock(hashtextextended(OLD.tenant_id || chr(31) || OLD.decision_id, 0));
        IF NOT NEW.revoked THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_INVALID_REVOCATION';
        END IF;
    END IF;
    RETURN NEW;
END
$$;

CREATE FUNCTION guard_finish() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, decision_assurance_guard, pg_temp AS $$
DECLARE
    t_guard timestamptz;
    proofs jsonb;
    approval_ref text;
    authority_revision bigint;
BEGIN
    IF NEW.tenant_id IS DISTINCT FROM nullif(current_setting('decision_assurance.tenant_id', true), '') THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'DA_GUARD_TENANT_MISMATCH';
    END IF;
    IF NOT EXISTS (SELECT FROM bound_cases WHERE tenant_id = NEW.tenant_id AND decision_id = NEW.decision_id) THEN
        RETURN NULL;
    END IF;
    -- Check the exact standalone client command. SET CONSTRAINTS (including
    -- IMMEDIATE set before the write), implicit commit and multi-command SQL fail.
    IF pg_catalog.current_query() IS DISTINCT FROM 'COMMIT' THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_COMMIT_REQUIRED';
    END IF;
    PERFORM lock_tenant(NEW.tenant_id);
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.tenant_id || chr(31) || NEW.decision_id, 0));
    t_guard := guard_clock();
    proofs := check_evidence(NEW.tenant_id, NEW.decision_id, NEW.document_json, t_guard);
    IF NEW.document_json->>'status' = 'APPROVED' THEN
        SELECT i.review_ref, a.revision INTO approval_ref, authority_revision
        FROM approval_intents i JOIN reviews r USING (tenant_id, decision_id, review_ref)
        JOIN authority a USING (tenant_id)
        WHERE i.tenant_id = NEW.tenant_id AND i.decision_id = NEW.decision_id
            AND i.transaction_id = pg_current_xact_id() AND r.revision = a.revision;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'DA_GUARD_REVIEW_CHANGED';
        END IF;
        INSERT INTO approval_receipts VALUES
            (NEW.tenant_id, NEW.decision_id, approval_ref, t_guard, authority_revision, proofs);
    END IF;
    RETURN NULL;
END
$$;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA decision_assurance_guard FROM PUBLIC;
GRANT EXECUTE ON FUNCTION lock_tenant(text, boolean), guard_clock(), check_evidence(text, text, jsonb, timestamptz)
    TO decision_assurance_application;
GRANT SELECT ON approval_intents TO decision_assurance_application;

CREATE TRIGGER da_guard_mutation BEFORE UPDATE OR DELETE ON public.decisions
FOR EACH ROW EXECUTE FUNCTION guard_mutation();
CREATE TRIGGER da_guard_authority_revocation BEFORE UPDATE ON authority
FOR EACH ROW EXECUTE FUNCTION guard_revocation();
CREATE TRIGGER da_guard_case_revocation BEFORE UPDATE ON verifications
FOR EACH ROW EXECUTE FUNCTION guard_revocation();
CREATE CONSTRAINT TRIGGER da_guard_at_commit AFTER UPDATE ON public.decisions
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
WHEN (
    OLD.document_json->'evidence' IS DISTINCT FROM NEW.document_json->'evidence'
    OR (OLD.document_json->>'status' IS DISTINCT FROM 'APPROVED' AND NEW.document_json->>'status' = 'APPROVED')
) EXECUTE FUNCTION guard_finish();
