-- ===========================================================================
-- GENERATED FILE — do not edit by hand.
-- Source: backend/db/migrations/postgres/000028_donor_strains.down.sql
-- Regenerate: python3 scripts/gen_mysql_migrations.py
-- ===========================================================================

ALTER TABLE donor_cell_line DROP FOREIGN KEY fk_donor_cell_line_strain;
ALTER TABLE donor_cell_line DROP COLUMN strain_id;
DROP TABLE donor_strain;
