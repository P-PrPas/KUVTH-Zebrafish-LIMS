ALTER TABLE historical_lot DROP CONSTRAINT IF EXISTS fk_historical_lot_donor;
ALTER TABLE historical_lot DROP COLUMN donor_cell_line_id;
