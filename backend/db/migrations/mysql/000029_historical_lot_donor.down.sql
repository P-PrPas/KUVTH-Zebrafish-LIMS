-- ===========================================================================
-- GENERATED FILE — do not edit by hand.
-- Source: backend/db/migrations/postgres/000029_historical_lot_donor.down.sql
-- Regenerate: python3 scripts/gen_mysql_migrations.py
-- ===========================================================================

ALTER TABLE historical_lot DROP FOREIGN KEY fk_historical_lot_donor;
ALTER TABLE historical_lot DROP COLUMN donor_cell_line_id;
