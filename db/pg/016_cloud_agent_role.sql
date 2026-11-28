-- cloud_agent: the write role for cloud agents (claude.ai/code sessions, scheduled tasks).
--   reads   everything in the five schemas
--   writes  tracker.* (trk: status, notes, contacts, fields, applications, application_bullet)
--           jobs.decision_queue (build / pass / hold decisions)
--           resume content tables: INSERT and UPDATE only, never DELETE (bullet_authoring.md:
--           "rewrite in place, never delete"); Jeff approves every batch before it is written
--   never   resume.action_verbs (Forester's replica), resume.users, backup tables, the pipeline's
--           snapshot tables (jobs.fit_snapshot, snapshot_run, ...), control.*, any DDL
-- Safe to re-run; run as the owner. No password here: it is set outside the repo and kept only in
-- the claude.ai/code environment and ~/jobsearch/.env.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cloud_agent') THEN
    CREATE ROLE cloud_agent LOGIN;
  END IF;
END $$;

ALTER ROLE cloud_agent SET statement_timeout = '30s';
ALTER ROLE cloud_agent SET lock_timeout = '5s';
ALTER ROLE cloud_agent SET idle_in_transaction_session_timeout = '60s';

DO $$
DECLARE s text; t text;
BEGIN
  FOREACH s IN ARRAY ARRAY['resume', 'tracker', 'jobs', 'control', 'reporting'] LOOP
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s) THEN
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO cloud_agent', s);
      EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO cloud_agent', s);
      EXECUTE format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO cloud_agent', s);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO cloud_agent', s);
    END IF;
  END LOOP;

  -- tracker: full row access (trk removes contact links)
  IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'tracker') THEN
    GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA tracker TO cloud_agent;
    GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA tracker TO cloud_agent;
    ALTER DEFAULT PRIVILEGES IN SCHEMA tracker GRANT INSERT, UPDATE, DELETE ON TABLES TO cloud_agent;
    ALTER DEFAULT PRIVILEGES IN SCHEMA tracker GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO cloud_agent;
  END IF;

  IF to_regclass('jobs.decision_queue') IS NOT NULL THEN
    GRANT INSERT, UPDATE, DELETE ON jobs.decision_queue TO cloud_agent;
    GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA jobs TO cloud_agent;
  END IF;

  -- resume content: insert and update only
  FOREACH t IN ARRAY ARRAY['master_bullets', 'bullet_contexts', 'career_projects', 'resume_experience_block',
                           'tag_catalog', 'bullet_exclusions', 'phrase', 'phrase_alias', 'phrase_bullet',
                           'phrase_duty_slot'] LOOP
    IF to_regclass('resume.' || t) IS NOT NULL THEN
      EXECUTE format('GRANT INSERT, UPDATE ON resume.%I TO cloud_agent', t);
    END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'resume') THEN
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA resume TO cloud_agent;
  END IF;
END $$;
