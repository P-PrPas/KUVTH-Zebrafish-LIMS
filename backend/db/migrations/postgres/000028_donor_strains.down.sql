ALTER TABLE donor_cell_line DROP CONSTRAINT IF EXISTS fk_donor_cell_line_strain;
ALTER TABLE donor_cell_line DROP COLUMN strain_id;
DROP TABLE donor_strain;
