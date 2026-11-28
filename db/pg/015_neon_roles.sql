-- Roles and database settings for the hosted (Neon) resume database. Safe to re-run; run it as the
-- database owner (resume_owner on Neon). Re-run it after any reload from a dump: pg_dump/pg_restore with
-- --no-privileges carries no GRANTs, and database-level settings are never in a schema dump.
--
--   resume_app  read/write rows (the pipeline, trk, the applet, refresh scripts). No DDL: migrations run
--               as the owner.
--   resume_ro   read-only, for the MCP lookup server and cloud agent sessions; replaces claude_ro.
--
-- No passwords here. They are set outside the repo and kept in ~/jobsearch/.env (mode 600).
-- Roles are created with SQL, not the Neon console: console-made roles join neon_superuser.

-- Database settings the local server had (ALTER DATABASE resume SET ...) that a dump does not carry.
DO $$
BEGIN
  EXECUTE format('ALTER DATABASE %I SET search_path = resume, public', current_database());
  EXECUTE format('ALTER DATABASE %I SET timezone = %L', current_database(), 'America/New_York');
END $$;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'resume_app') THEN
    CREATE ROLE resume_app LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'resume_ro') THEN
    CREATE ROLE resume_ro LOGIN;
  END IF;
END $$;

-- resume_ro: read-only by default, short timeouts, like the local claude_ro guard.
ALTER ROLE resume_ro SET default_transaction_read_only = on;
ALTER ROLE resume_ro SET statement_timeout = '15s';
ALTER ROLE resume_ro SET lock_timeout = '2s';
ALTER ROLE resume_ro SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE resume_app SET idle_in_transaction_session_timeout = '10min';

DO $$
DECLARE s text;
BEGIN
  EXECUTE format('REVOKE CREATE ON DATABASE %I FROM PUBLIC', current_database());
  FOREACH s IN ARRAY ARRAY['resume', 'tracker', 'jobs', 'control', 'reporting'] LOOP
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s) THEN
      EXECUTE format('GRANT USAGE ON SCHEMA %I TO resume_app, resume_ro', s);
      EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO resume_app', s);
      EXECUTE format('GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %I TO resume_app', s);
      EXECUTE format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO resume_app, resume_ro', s);
      EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO resume_ro', s);
      -- Objects the owner creates later get the same grants.
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO resume_app', s);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO resume_app', s);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT ON TABLES TO resume_ro', s);
    END IF;
  END LOOP;
END $$;

-- resume.action_verbs is a read-only replica owned by Forester: the app may read it, never change it.
-- The Forester refresh runs as the owner.
DO $$
BEGIN
  IF to_regclass('resume.action_verbs') IS NOT NULL THEN  -- absent in a fresh test database
    REVOKE INSERT, UPDATE, DELETE ON resume.action_verbs FROM resume_app;
  END IF;
END $$;
