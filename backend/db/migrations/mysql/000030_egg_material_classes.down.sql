-- ===========================================================================
-- GENERATED FILE — do not edit by hand.
-- Source: backend/db/migrations/postgres/000030_egg_material_classes.down.sql
-- Regenerate: python3 scripts/gen_mysql_migrations.py
-- ===========================================================================

ALTER TABLE recipient_egg_lot DROP FOREIGN KEY fk_recipient_egg_lot_breed;
ALTER TABLE recipient_egg_lot DROP COLUMN breed_id;
DROP TABLE recipient_egg_breed;
ALTER TABLE csof_lot DROP FOREIGN KEY fk_csof_lot_medium;
ALTER TABLE csof_lot DROP COLUMN medium_id;
DROP TABLE egg_holding_medium;
