# Neon: hosted copy of the resume / tracker database

An optional cloud PostgreSQL copy of the local `resume` database (schemas `resume`,
`tracker`, `jobs`) on [Neon](https://neon.tech), for tools that can't reach a laptop.

| | |
|---|---|
| Neon project | `jobsearch` (Postgres 16, AWS us-east-1, free plan) |
| Database | `resume` |
| Created | 2026-11-27, empty. No data has been copied yet |
| Source of truth | **The local database.** `trk`, the pipeline, the MCP lookup server and backups all still point at localhost (`TRACKER_PGDATABASE`, default `resume`). Nothing in this repo reads Neon yet |

## Connection string

- It lives **only** in the gitignored `.env`, as `NEON_RESUME_URL` (see `.env.template`).
  Use the **direct** (not pooled) connection string: `pg_restore` needs it.
- Never commit it, paste it into a doc or an issue, or print it in a terminal session. Load it
  without echoing: `set -a; . ./.env; set +a`, then use `"$NEON_RESUME_URL"`.
- Check `.env` is still ignored before any commit: `git check-ignore .env`.

## Free-plan limits that shape how it's used

- 1 GB storage, 100 compute-hours a month, 6 hours of restore history; compute sleeps after
  5 idle minutes.
- **Don't poll it on a timer.** Every query wakes the compute and spends the monthly hours.
- 6 hours of history isn't a backup: once Neon is primary, nightly dumps must go elsewhere.

## Copying the data up (not done yet)

A one-time `pg_dump` of the three schemas with `--no-owner --no-privileges`, a
`pg_restore` into `$NEON_RESUME_URL`, a row-count comparison per table, then deleting the
dump file. It copies; it doesn't cut over.

## Cutover (later, a separate decision)

Neon would become the single writer: `trk`, the MCP lookup server, the snapshot push and the
reporting readers get repointed, and backups dump Neon. Until that's decided and done, treat
the Neon copy as read-only and possibly stale.
