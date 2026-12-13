\set ON_ERROR_STOP on

BEGIN;

SET LOCAL ROLE rflow_migrator;
SELECT rflow.validate_legacy_import();

COMMIT;
