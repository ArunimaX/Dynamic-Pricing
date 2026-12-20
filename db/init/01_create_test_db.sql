-- Runs once, the first time the Postgres container starts with an empty volume.
-- A separate database for integration tests so tests never touch demo data.
CREATE DATABASE uc4_test;
