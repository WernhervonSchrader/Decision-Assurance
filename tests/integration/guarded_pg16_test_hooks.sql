-- Test barriers and frozen clock. Never install with the isolated adapter itself.
CREATE SCHEMA guard_test;
REVOKE ALL ON SCHEMA guard_test FROM PUBLIC;
CREATE TABLE guard_test.controls (tenant_id text, phase text, key bigint, PRIMARY KEY (tenant_id, phase));
CREATE TABLE guard_test.clock (tenant_id text PRIMARY KEY, ts timestamptz NOT NULL);
GRANT USAGE ON SCHEMA guard_test TO decision_assurance_migration;
GRANT SELECT ON guard_test.clock TO decision_assurance_migration;

CREATE OR REPLACE FUNCTION decision_assurance_guard.guard_clock() RETURNS timestamptz
LANGUAGE sql VOLATILE SET search_path = pg_catalog AS $$
    SELECT coalesce(
        (SELECT ts FROM guard_test.clock WHERE tenant_id = current_setting('decision_assurance.tenant_id', true)),
        clock_timestamp()
    )
$$;

CREATE FUNCTION guard_test.pause() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    phase_name text := TG_ARGV[0];
    control guard_test.controls%ROWTYPE;
BEGIN
    IF phase_name = 'before' THEN
        IF NEW.operation NOT LIKE 'decision:transition:%:APPROVED' THEN RETURN NEW; END IF;
    END IF;
    IF phase_name = 'revoke' THEN
        IF NEW.event_json->>'event_type' IS DISTINCT FROM 'evidence.revoked' THEN RETURN NEW; END IF;
    END IF;
    SELECT * INTO control FROM guard_test.controls WHERE tenant_id = NEW.tenant_id AND phase = phase_name;
    IF NOT FOUND THEN RETURN NEW; END IF;
    PERFORM pg_advisory_xact_lock(control.key);
    IF phase_name = 'revoke' AND EXISTS (
        SELECT FROM guard_test.controls WHERE tenant_id = NEW.tenant_id AND phase = 'rollback'
    ) THEN
        RAISE EXCEPTION 'TEST_REVOCATION_ROLLBACK';
    END IF;
    RETURN NEW;
END
$$;

-- This helper runs as invoker in the tested connection and attempts the benign
-- early-check command against the actual deferred guard.
CREATE FUNCTION guard_test.immediate() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF NOT pg_has_role(session_user, 'decision_assurance_guard_approver', 'MEMBER') THEN
        RETURN NEW;
    END IF;
    IF guard_test.request_immediate(NEW.tenant_id, TG_ARGV[0]) THEN
        SET CONSTRAINTS ALL IMMEDIATE;
    END IF;
    RETURN NEW;
END
$$;
CREATE FUNCTION guard_test.request_immediate(t text, p text) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT EXISTS (SELECT FROM guard_test.controls WHERE tenant_id=t AND phase=p)
$$;
CREATE FUNCTION guard_test.invalidate_tenant() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF NOT pg_has_role(session_user, 'decision_assurance_guard_approver', 'MEMBER') THEN
        RETURN NEW;
    END IF;
    IF guard_test.request_immediate(NEW.tenant_id, 'tenant_missing') THEN
        PERFORM set_config('decision_assurance.tenant_id', '', true);
    ELSIF guard_test.request_immediate(NEW.tenant_id, 'tenant_mismatch') THEN
        PERFORM set_config('decision_assurance.tenant_id', 'test-wrong-tenant', true);
    END IF;
    RETURN NEW;
END
$$;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA guard_test FROM PUBLIC;
GRANT USAGE ON SCHEMA guard_test TO decision_assurance_guard_approver;
GRANT EXECUTE ON FUNCTION guard_test.request_immediate(text, text) TO decision_assurance_guard_approver;

CREATE TRIGGER test_pause_before_commit BEFORE INSERT ON public.idempotency
FOR EACH ROW EXECUTE FUNCTION guard_test.pause('before');
CREATE TRIGGER test_pause_after_guard AFTER INSERT ON decision_assurance_guard.approval_receipts
FOR EACH ROW EXECUTE FUNCTION guard_test.pause('after');
CREATE TRIGGER test_pause_revocation AFTER INSERT ON public.audit_events
FOR EACH ROW EXECUTE FUNCTION guard_test.pause('revoke');
CREATE TRIGGER test_early_pending BEFORE INSERT ON public.idempotency
FOR EACH ROW WHEN (NEW.operation LIKE 'decision:transition:%:APPROVED')
EXECUTE FUNCTION guard_test.immediate('immediate_pending');
CREATE TRIGGER test_early_mode BEFORE INSERT ON decision_assurance_guard.approval_intents
FOR EACH ROW EXECUTE FUNCTION guard_test.immediate('immediate_mode');
CREATE TRIGGER test_change_tenant_after_staging AFTER INSERT ON public.idempotency
FOR EACH ROW WHEN (NEW.operation LIKE 'decision:transition:%:APPROVED')
EXECUTE FUNCTION guard_test.invalidate_tenant();
