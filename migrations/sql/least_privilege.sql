-- =============================================================================================
-- ORCA AI - least-privilege database setup (Agent 3). See docs/DATABASE.md "Least privilege".
--
-- Run ONCE as a privileged user (Cloud SQL: the `postgres` user / cloudsqlsuperuser member)
-- connected to the target database. It never touches other schemas' objects.
--
--   psql "host=... dbname=orca_ai user=postgres" \
--        -v schema=orca_ai -v migrator=orca_ai_migrator -v runtime=orca_ai_app \
--        -f migrations/sql/least_privilege.sql
--
-- Roles:
--   :migrator - owns the schema and runs Alembic (DDL). Used only by the migration job.
--   :runtime  - the Cloud Run service. DML only (SELECT/INSERT/UPDATE/DELETE) on tables in
--               :schema, USAGE on its sequences. No CREATE anywhere, no access to `public`
--               or to any other application's schema on a shared instance.
--
-- Passwords: this script creates NOLOGIN roles. Either
--   (a) Cloud SQL IAM database authentication (recommended, no passwords): create IAM users
--       with `gcloud sql users create SA@PROJECT.iam --type=cloud_iam_service_account ...` and
--       `GRANT :runtime TO "SA@PROJECT.iam";` (service-account user names drop the
--       ".gserviceaccount.com" suffix), or
--   (b) password login: `ALTER ROLE ... LOGIN PASSWORD '<from Secret Manager>'` executed
--       separately (never commit passwords).
-- =============================================================================================

\set ON_ERROR_STOP on

-- Optional when ORCA AI gets its own database on a shared instance (run from another DB):
--   CREATE DATABASE orca_ai;
--   REVOKE ALL ON DATABASE orca_ai FROM PUBLIC;

-- (psql does not interpolate :'vars' inside DO $$ blocks, hence SELECT ... \gexec.)
SELECT format('CREATE ROLE %I NOLOGIN', :'migrator')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'migrator') \gexec
SELECT format('CREATE ROLE %I NOLOGIN', :'runtime')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'runtime') \gexec

-- Cloud SQL's `postgres` is not a superuser: on PostgreSQL 16+ a CREATEROLE user gets only
-- ADMIN on the roles it creates, but ALTER SCHEMA ... OWNER / ALTER DEFAULT PRIVILEGES FOR ROLE
-- need membership with SET. Grant it to the running admin (no-op for a real superuser).
SELECT format('GRANT %I TO CURRENT_USER', :'migrator')
 WHERE NOT pg_has_role(current_user, :'migrator', 'SET') \gexec

-- Database-level: connect only; the runtime role may not create schemas.
-- NOTE: TEMPORARY is granted to PUBLIC by default, so revoking it from the role alone is a
-- no-op. On a database dedicated to ORCA AI also run:
--   REVOKE TEMPORARY ON DATABASE <db> FROM PUBLIC;
-- (do NOT do that on a database shared with other applications without checking them).
SELECT format('GRANT CONNECT ON DATABASE %I TO %I, %I', current_database(), :'migrator', :'runtime') \gexec
SELECT format('REVOKE CREATE, TEMPORARY ON DATABASE %I FROM %I', current_database(), :'runtime') \gexec

-- PostgreSQL >= 15 no longer grants CREATE on public to PUBLIC; make it explicit anyway.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- Dedicated schema owned by the migration role (Alembic's version table lives here too).
SELECT format('CREATE SCHEMA IF NOT EXISTS %I AUTHORIZATION %I', :'schema', :'migrator') \gexec
SELECT format('ALTER SCHEMA %I OWNER TO %I', :'schema', :'migrator') \gexec
SELECT format('REVOKE ALL ON SCHEMA %I FROM PUBLIC', :'schema') \gexec

-- Runtime: use the schema, DML on its tables, sequences for BIGSERIAL ids. No CREATE.
SELECT format('GRANT USAGE ON SCHEMA %I TO %I', :'schema', :'runtime') \gexec
SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
              :'schema', :'runtime') \gexec
SELECT format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO %I',
              :'schema', :'runtime') \gexec

-- Future tables/sequences created by the migrator are granted automatically.
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I '
              'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
              :'migrator', :'schema', :'runtime') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I '
              'GRANT USAGE, SELECT ON SEQUENCES TO %I',
              :'migrator', :'schema', :'runtime') \gexec

-- The runtime must not rewrite Alembic's bookkeeping.
SELECT format('REVOKE INSERT, UPDATE, DELETE ON %I.alembic_version FROM %I', :'schema', :'runtime')
  FROM pg_tables WHERE schemaname = :'schema' AND tablename = 'alembic_version' \gexec

-- Session defaults for the runtime role (the app also sets search_path per connection).
SELECT format('ALTER ROLE %I SET search_path = %I', :'runtime', :'schema') \gexec
SELECT format('ALTER ROLE %I SET statement_timeout = %L', :'runtime', '60s') \gexec
SELECT format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', :'runtime', '120s') \gexec
