-- ===========================================================================
-- GENERATED FILE — do not edit by hand.
-- Source: backend/db/migrations/postgres/000029_historical_lot_donor.up.sql
-- Regenerate: python3 scripts/gen_mysql_migrations.py
-- ===========================================================================

ALTER TABLE historical_lot ADD COLUMN donor_cell_line_id CHAR(36) NULL;
CREATE INDEX ix_historical_lot_donor ON historical_lot (donor_cell_line_id);
ALTER TABLE historical_lot ADD CONSTRAINT fk_historical_lot_donor
    FOREIGN KEY (donor_cell_line_id) REFERENCES donor_cell_line (id);
