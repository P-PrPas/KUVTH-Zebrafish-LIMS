ALTER TABLE recipient_egg_lot DROP CONSTRAINT IF EXISTS fk_recipient_egg_lot_breed;
ALTER TABLE recipient_egg_lot DROP COLUMN breed_id;
DROP TABLE recipient_egg_breed;
ALTER TABLE csof_lot DROP CONSTRAINT IF EXISTS fk_csof_lot_medium;
ALTER TABLE csof_lot DROP COLUMN medium_id;
DROP TABLE egg_holding_medium;
