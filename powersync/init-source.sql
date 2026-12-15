-- One-off setup of the Acta database as a PowerSync source and of the
-- PowerSync bucket storage, for the local-first spike (ADR 0040).
--
-- Needs ``wal_level = logical`` on the server, which only takes effect after
-- a Postgres restart. The dev overlay docker-compose.powersync.yml sets it
-- for the local stack. On production it is the owner's call; nothing here
-- changes data.
--
-- Run as the database owner against the ``acta`` database:
--   psql -U acta -d acta -v ps_password="'...'" -v storage_password="'...'" -f powersync/init-source.sql

-- Read-only replication role. SELECT on the synced tables is all it needs;
-- BYPASSRLS is harmless here because Acta uses no row-level security.
CREATE ROLE powersync_role WITH REPLICATION BYPASSRLS LOGIN PASSWORD :ps_password;
GRANT SELECT ON
    workspaces_workspace,
    workspaces_workspacemember,
    projects_project,
    tasks_task,
    tasks_task_labels,
    labels_label,
    milestones_milestone,
    cycles_cycle,
    accounts_publicprofile
TO powersync_role;

-- accounts_user is left out on purpose: PowerSync copies whole source rows
-- into its storage, password hashes included, whatever the streams select.
-- People are published through accounts_publicprofile, which holds nothing
-- secret.
--
-- Only the tables the client reads. Listing them (instead of FOR ALL
-- TABLES) keeps the activity log, the event stream and django-q, which are
-- written on every change, out of the replication stream.
CREATE PUBLICATION powersync FOR TABLE
    workspaces_workspace,
    workspaces_workspacemember,
    projects_project,
    tasks_task,
    tasks_task_labels,
    labels_label,
    milestones_milestone,
    cycles_cycle,
    accounts_publicprofile;

-- Bucket storage lives in its own database on the same server (Postgres
-- 14+ allows that). PowerSync creates its schema there on first start.
CREATE ROLE powersync_storage_user WITH LOGIN PASSWORD :storage_password;
CREATE DATABASE powersync_storage OWNER powersync_storage_user;

-- Databases set up before the people table existed (S7) only need:
--   GRANT SELECT ON accounts_publicprofile TO powersync_role;
--   ALTER PUBLICATION powersync ADD TABLE accounts_publicprofile;
