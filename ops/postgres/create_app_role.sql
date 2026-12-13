\set ON_ERROR_STOP on

BEGIN;

ALTER ROLE rflow_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
ALTER ROLE rflow_migrator NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
ALTER ROLE rflow_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='rflow_authorizer') THEN
        CREATE ROLE rflow_authorizer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOINHERIT NOREPLICATION NOBYPASSRLS;
    END IF;
END
$$;
ALTER ROLE rflow_authorizer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOINHERIT NOREPLICATION NOBYPASSRLS;

DO $$
BEGIN
    IF pg_has_role('rflow_app','rflow_owner','MEMBER')
       OR pg_has_role('rflow_app','rflow_migrator','MEMBER') THEN
        RAISE EXCEPTION 'rflow_app must not inherit owner or migrator privileges';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_auth_members
        WHERE member=(SELECT oid FROM pg_roles WHERE rolname='rflow_app')
    ) THEN
        RAISE EXCEPTION 'rflow_app must not belong to any database role';
    END IF;
    IF (SELECT rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole
        OR rolreplication OR rolinherit OR NOT rolcanlogin
        FROM pg_roles WHERE rolname='rflow_app') THEN
        RAISE EXCEPTION 'rflow_app must be a non-privileged NOINHERIT login';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_auth_members
        WHERE member=(SELECT oid FROM pg_roles WHERE rolname='rflow_authorizer')
    ) THEN
        RAISE EXCEPTION 'rflow_authorizer must not inherit any database role';
    END IF;
END
$$;

SELECT format('GRANT CONNECT ON DATABASE %I TO rflow_app', current_database())
\gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO rflow_authorizer', current_database())
\gexec
GRANT USAGE ON SCHEMA rflow TO rflow_app;
GRANT USAGE ON SCHEMA rflow TO rflow_authorizer;
ALTER ROLE rflow_app SET search_path = rflow, pg_catalog;
ALTER ROLE rflow_authorizer SET search_path = rflow, pg_catalog;
REVOKE ALL ON ALL TABLES IN SCHEMA rflow FROM rflow_app;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA rflow FROM rflow_app;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA rflow FROM PUBLIC, rflow_app, rflow_authorizer;
ALTER DEFAULT PRIVILEGES FOR ROLE rflow_owner IN SCHEMA rflow
    REVOKE ALL ON TABLES FROM rflow_app;
ALTER DEFAULT PRIVILEGES FOR ROLE rflow_owner IN SCHEMA rflow
    REVOKE ALL ON SEQUENCES FROM rflow_app;
ALTER DEFAULT PRIVILEGES FOR ROLE rflow_owner IN SCHEMA rflow
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

GRANT SELECT, INSERT, UPDATE ON TABLE
    rflow.acquisition_jobs, rflow.actions, rflow.ai_budget_config,
    rflow.ai_budget_reservations, rflow.ai_cost_control_state, rflow.ai_model_pricing,
    rflow.campaign_mailboxes,     rflow.campaigns, rflow.companies, rflow.company_contacts, rflow.company_profiles,
    rflow.contact_addresses, rflow.contacts, rflow.conversations, rflow.discovery_sources,
    rflow.email_attachments, rflow.email_patterns, rflow.feedback, rflow.imap_sync_state,
    rflow.inbox_messages, rflow.inbox_reply_reviews, rflow.inbox_sync_runs,
    rflow.ares_enrichments, rflow.autonomous_jobs, rflow.autonomous_schedule,
    rflow.test_deliveries,
    rflow.knowledge_entries, rflow.mailboxes, rflow.observations, rflow.outbox,
    rflow.outbox_attempts, rflow.outreach_contacts, rflow.outreach_messages,
    rflow.outreach_followups, rflow.outreach_sync_queue, rflow.outreach_email_checks, rflow.outreach_policy,
    rflow.outreach_send_attempts, rflow.processed_replies, rflow.profile_attempts,
    rflow.project_file_sources, rflow.prospects, rflow.prospect_scores,
    rflow.reconciliation_queue, rflow.rate_limit_counters, rflow.rate_limit_state,
    rflow.runs, rflow.settings, rflow.signal_codes, rflow.worker_registry,
    rflow.runtime_state, rflow.circuit_breakers, rflow.homeostasis_events,
    rflow.telephony_call_events, rflow.usage_events, rflow.usage_log
TO rflow_app;

GRANT SELECT, INSERT ON TABLE
    rflow.audit_log, rflow.company_profile_versions, rflow.company_profile_facts,
    rflow.outbox_revisions, rflow.autonomous_audit, rflow.sent_notifications,
    rflow.decision_maker_evidence, rflow.draft_authorizations,
    rflow.knowledge_review_history, rflow.email_verification_history,
    rflow.messages, rflow.outreach_events, rflow.outreach_suppressions
TO rflow_app;
GRANT SELECT, INSERT, DELETE ON TABLE rflow.outreach_followup_draft_queue TO rflow_app;
GRANT SELECT, INSERT ON TABLE rflow.suppressions TO rflow_app;
GRANT SELECT ON TABLE
    rflow.schema_status, rflow.schema_migrations, rflow.send_policy, rflow.legacy_import_runs,
    rflow.legacy_lead_imports, rflow.legacy_outreach_events, rflow.legacy_messages,
    rflow.legacy_source_map, rflow.outreach_authorizations
TO rflow_app;
GRANT EXECUTE ON FUNCTION
    rflow.json_valid(text), rflow.json_extract(text,text),
    rflow.datetime(text), rflow.datetime(text,text),
    rflow.date(text), rflow.date(text,text), rflow.julianday(text)
TO rflow_app;
GRANT EXECUTE ON FUNCTION rflow.record_outreach_authorization(jsonb) TO rflow_authorizer;
GRANT EXECUTE ON FUNCTION rflow.validate_legacy_import() TO rflow_migrator;
GRANT DELETE ON TABLE
    rflow.settings, rflow.knowledge_entries
TO rflow_app;
GRANT USAGE, SELECT ON SEQUENCE rflow.outreach_authorizations_id_seq TO rflow_app;

GRANT USAGE ON SCHEMA rflow TO rflow_migrator;
GRANT SELECT, INSERT, UPDATE ON TABLE
    rflow.contacts, rflow.contact_addresses, rflow.reconciliation_queue,
    rflow.legacy_import_runs
TO rflow_migrator;
GRANT SELECT, INSERT ON TABLE
    rflow.legacy_lead_imports, rflow.legacy_outreach_events,
    rflow.legacy_messages, rflow.legacy_source_map
TO rflow_migrator;

REVOKE ALL ON FUNCTION
    rflow.reject_immutable_row_mutation(),
    rflow.reject_suppression_mutation(),
    rflow.reject_unknown_signal_code(),
    rflow.protect_outreach_policy()
FROM PUBLIC, rflow_app;

COMMIT;
