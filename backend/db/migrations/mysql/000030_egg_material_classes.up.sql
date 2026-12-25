-- ===========================================================================
-- GENERATED FILE — do not edit by hand.
-- Source: backend/db/migrations/postgres/000030_egg_material_classes.up.sql
-- Regenerate: python3 scripts/gen_mysql_migrations.py
-- ===========================================================================

CREATE TABLE recipient_egg_breed (
    id CHAR(36) NOT NULL,
    code VARCHAR(100) NOT NULL,
    code_norm VARCHAR(100) GENERATED ALWAYS AS (LOWER(TRIM(code))) STORED,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at DATETIME(3) NOT NULL,
    updated_at DATETIME(3) NOT NULL,
    deleted_at DATETIME(3) NULL,
    row_version BIGINT NOT NULL DEFAULT 1,
    CONSTRAINT pk_recipient_egg_breed PRIMARY KEY (id),
    CONSTRAINT uq_recipient_egg_breed_code UNIQUE (code_norm)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Legacy lot labels are retained without inferring a class from a date or identifier.
ALTER TABLE recipient_egg_lot ADD COLUMN breed_id CHAR(36) NULL;
CREATE INDEX ix_recipient_egg_lot_breed ON recipient_egg_lot (breed_id);
ALTER TABLE recipient_egg_lot ADD CONSTRAINT fk_recipient_egg_lot_breed
    FOREIGN KEY (breed_id) REFERENCES recipient_egg_breed (id);

CREATE TABLE egg_holding_medium (
    id CHAR(36) NOT NULL,
    code VARCHAR(100) NOT NULL,
    code_norm VARCHAR(100) GENERATED ALWAYS AS (LOWER(TRIM(code))) STORED,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at DATETIME(3) NOT NULL,
    updated_at DATETIME(3) NOT NULL,
    deleted_at DATETIME(3) NULL,
    row_version BIGINT NOT NULL DEFAULT 1,
    CONSTRAINT pk_egg_holding_medium PRIMARY KEY (id),
    CONSTRAINT uq_egg_holding_medium_code UNIQUE (code_norm)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Legacy lot labels are retained without inferring a class from a date or identifier.
ALTER TABLE csof_lot ADD COLUMN medium_id CHAR(36) NULL;
CREATE INDEX ix_csof_lot_medium ON csof_lot (medium_id);
ALTER TABLE csof_lot ADD CONSTRAINT fk_csof_lot_medium
    FOREIGN KEY (medium_id) REFERENCES egg_holding_medium (id);
