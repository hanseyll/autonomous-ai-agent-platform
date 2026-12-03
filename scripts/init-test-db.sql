-- Separate database for the PostgreSQL integration tests (TEST_DATABASE_URL),
-- so running them never touches the demo data in the `agent` database.
CREATE DATABASE agent_test OWNER agent;
