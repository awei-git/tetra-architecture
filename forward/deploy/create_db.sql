-- The forward pit database and its role. Run once as a cluster superuser, e.g.
--   sudo -u postgres psql -v ON_ERROR_STOP=1 -f create_db.sql
-- The role has the same name as the service's OS user, so it logs in over the local socket by
-- peer auth with no password. It owns this database only and gets nothing in the research
-- database.
CREATE ROLE tetra_pit_forward LOGIN;
CREATE DATABASE tetra_pit_forward OWNER tetra_pit_forward ENCODING 'UTF8' TEMPLATE template0;
REVOKE CONNECT ON DATABASE tetra_pit_forward FROM PUBLIC;
GRANT CONNECT ON DATABASE tetra_pit_forward TO tetra_pit_forward;
