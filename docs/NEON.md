# Neon: the live resume / tracker database

Since 2026-11-27 the `resume` database (schemas `resume`, `tracker`, `jobs`, `control`,
`reporting`) lives on [Neon](https://neon.tech). The local Postgres copy on the Vostro is frozen
as of the cutover; don't write to it.

| | |
|---|---|
| Neon project | `jobsearch` (Postgres 16, AWS us-east-1, free plan) |
| Database | `resume` |
| Copied | 2026-11-27: all 5 schemas, then every table's count and content checksum verified equal |
| Source of truth | **Neon.** `trk`, the pipeline, the applet, the MCP lookup server and the keystone scripts read the URLs below |

## Roles and connection strings

| Role | `.env` variable | Can | Used by |
|---|---|---|---|
| `resume_ro` | `RESUME_RO_URL` | read only, 15 s statement timeout | MCP lookup server, cloud sessions, reports |
| `resume_app` | `RESUME_DB_URL` | read/write rows; no DDL; never `resume.action_verbs` | `db.connect()`: trk, applet, pipeline, inbox_watch |
| `resume_owner` | `NEON_RESUME_URL` | owner | `python -m backend.tracker.db migrate`, keystone `refresh_reporting.py` and `refresh_action_verbs.sh` |

- Roles and grants: `db/pg/015_neon_roles.sql` (re-run it as the owner after any reload).
- The strings live **only** in the gitignored `.env`. Never commit them, paste them in a doc or
  issue, or print them. Load without echoing: `set -a; . ./.env; set +a`.
- `backend/tracker/db.connect()` uses `RESUME_DB_URL` when called with no database name and no
  `TRACKER_PGDATABASE`. Any explicit name means the local server, so tests can never touch Neon.
- `migrate` with no `--db` runs as the owner (`NEON_RESUME_URL`).

## Cloud sessions (claude.ai/code)

The cloud sandbox blocks port 5432. Keystone's session-start hook
(`System/Context/Skills/scripts/cloud_session_start.sh`) starts a relay
(`neon_relay.py`: 127.0.0.1:15432 to Neon's WebSocket endpoint `wss://<host>/v2` on 443), points
`RESUME_RO_URL` / `RESUME_DB_URL` at it, and builds this repo's `.venv` and `trk` when the repo
is cloned next to keystone. The environment `keystone-assistant` holds `RESUME_RO_URL` only, so
cloud sessions read; tracker writes from the cloud need a narrow write role (not built yet).

## Free-plan limits that shape how it's used

- 1 GB storage, 100 compute-hours a month, 6 hours of restore history; compute sleeps after
  5 idle minutes.
- **Don't poll it on a timer** beyond what exists (hourly inbox_watch, the 9:00 sweep): every
  query wakes the compute.
- 6 hours of history isn't a backup: nightly dumps of Neon to Drive are the backup plan
  (`pg_backup.sh`, to be repointed).
