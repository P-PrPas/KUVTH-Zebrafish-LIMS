-- ===========================================================================
-- GENERATED FILE — do not edit by hand.
-- Source: backend/db/migrations/postgres/000028_donor_strains.up.sql
-- Regenerate: python3 scripts/gen_mysql_migrations.py
-- ===========================================================================

CREATE TABLE donor_strain (
    id CHAR(36) NOT NULL,
    code VARCHAR(50) NOT NULL,
    code_norm VARCHAR(50) GENERATED ALWAYS AS (LOWER(TRIM(code))) STORED,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at DATETIME(3) NOT NULL,
    updated_at DATETIME(3) NOT NULL,
    deleted_at DATETIME(3) NULL,
    row_version BIGINT NOT NULL DEFAULT 1,
    CONSTRAINT pk_donor_strain PRIMARY KEY (id),
    CONSTRAINT uq_donor_strain_code UNIQUE (code_norm)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Retain one display code per normalized strain and leave the donor rows untouched
-- apart from their new foreign key. The smallest donor ID gives a stable strain ID.
INSERT INTO donor_strain (id, code, active, created_at, updated_at)
SELECT donor.id, TRIM(donor.strain), TRUE, grouped.created_at, grouped.updated_at
FROM donor_cell_line donor
JOIN (
    SELECT MIN(id) AS id, MIN(created_at) AS created_at, MAX(updated_at) AS updated_at
    FROM donor_cell_line
    GROUP BY strain_norm
) grouped ON donor.id = grouped.id;

ALTER TABLE donor_cell_line ADD COLUMN strain_id CHAR(36) NULL;
UPDATE donor_cell_line
SET strain_id = (SELECT id FROM donor_strain WHERE code_norm = donor_cell_line.strain_norm);
ALTER TABLE donor_cell_line MODIFY strain_id CHAR(36) NOT NULL;
CREATE INDEX ix_donor_cell_line_strain ON donor_cell_line (strain_id);
ALTER TABLE donor_cell_line ADD CONSTRAINT fk_donor_cell_line_strain
    FOREIGN KEY (strain_id) REFERENCES donor_strain (id);
