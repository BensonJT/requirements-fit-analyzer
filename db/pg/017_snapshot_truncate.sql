-- pg_snapshot.py replaces jobs.fit_snapshot and jobs.decisions with TRUNCATE + COPY each night, connected as
-- resume_app. 015 grants resume_app SELECT/INSERT/UPDATE/DELETE only, so the first nightly run on Neon
-- (2026-12-02) failed with "permission denied for table fit_snapshot". TRUNCATE on these two tables only;
-- CLUSTER and ANALYZE stay owner-only (pg_snapshot skips them unless it connects as the owner).
-- Safe to re-run; run as the owner.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'resume_app') THEN
    IF to_regclass('jobs.fit_snapshot') IS NOT NULL THEN
      GRANT TRUNCATE ON jobs.fit_snapshot TO resume_app;
    END IF;
    IF to_regclass('jobs.decisions') IS NOT NULL THEN
      GRANT TRUNCATE ON jobs.decisions TO resume_app;
    END IF;
  END IF;
END $$;
