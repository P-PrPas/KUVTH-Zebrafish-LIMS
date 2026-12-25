-- Optional MySQL 8 master-data seed. Safe to re-run because normalized business
-- keys are unique and INSERT IGNORE skips rows already present.

INSERT IGNORE INTO site (id, code, name, active, created_at, updated_at) VALUES
    ('10000000-0000-7000-8000-000000000001', 'KU',  'Kasetsart University',    TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('10000000-0000-7000-8000-000000000002', 'MSU', 'Michigan State University', TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00');

INSERT IGNORE INTO operator (id, site_id, name, active, created_at, updated_at) VALUES
    ('20000000-0000-7000-8000-000000000001', '10000000-0000-7000-8000-000000000001', 'Jan',  TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('20000000-0000-7000-8000-000000000002', '10000000-0000-7000-8000-000000000001', 'June', TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('20000000-0000-7000-8000-000000000003', '10000000-0000-7000-8000-000000000001', 'Bee',  TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('20000000-0000-7000-8000-000000000004', '10000000-0000-7000-8000-000000000001', 'Toon', TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00');

INSERT IGNORE INTO experiment_group (id, code, name, description, active, created_at, updated_at) VALUES
    ('25000000-0000-7000-8000-000000000001', 'SCNT_CLONING', 'SCNT cloning programme',
     'Parent group for related SCNT cloning experiment batches.', TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00');

INSERT IGNORE INTO donor_strain (id, code, created_at, updated_at) VALUES
    ('31000000-0000-7000-8000-000000000001', 'AB', '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('31000000-0000-7000-8000-000000000002', 'TU', '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('31000000-0000-7000-8000-000000000003', 'NHGRI', '2026-01-01 00:00:00', '2026-01-01 00:00:00');

INSERT IGNORE INTO donor_cell_line (id, strain_id, strain, preparation, batch_code, active, created_at, updated_at)
SELECT v.id, s.id, s.code, v.preparation, NULL, TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'
FROM (
    SELECT '30000000-0000-7000-8000-000000000001' AS id, 'AB' AS strain, 'DISSOCIATED' AS preparation
UNION ALL
    SELECT '30000000-0000-7000-8000-000000000002', 'AB', 'CHUNKS'
UNION ALL
    SELECT '30000000-0000-7000-8000-000000000003', 'TU', 'DISSOCIATED'
UNION ALL
    SELECT '30000000-0000-7000-8000-000000000004', 'TU', 'CHUNKS'
UNION ALL
    SELECT '30000000-0000-7000-8000-000000000005', 'NHGRI', 'DISSOCIATED'
UNION ALL
    SELECT '30000000-0000-7000-8000-000000000006', 'NHGRI', 'CHUNKS'
) AS v
JOIN donor_strain s ON s.code_norm = LOWER(TRIM(v.strain));

INSERT IGNORE INTO treatment_group (id, code, name, arm_type, active, created_at, updated_at) VALUES
    ('40000000-0000-7000-8000-000000000001', 'CONTROL',          'SCNT control',             'SCNT',             TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('40000000-0000-7000-8000-000000000002', 'RK701',            'SCNT + RK701',             'SCNT',             TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('40000000-0000-7000-8000-000000000003', 'NATURAL_BREEDING', 'Natural breeding control', 'NATURAL_BREEDING', TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00'),
    ('40000000-0000-7000-8000-000000000004', 'IVF',              'IVF control',              'IVF',              TRUE, '2026-01-01 00:00:00', '2026-01-01 00:00:00');

-- Reference classes only. Each lot is recorded separately when its identity is known.
INSERT IGNORE INTO recipient_egg_breed (id, code, created_at, updated_at) VALUES
    ('32000000-0000-7000-8000-000000000001', 'TAB Taiwan', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
    ('32000000-0000-7000-8000-000000000002', 'Long Fin', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);
INSERT IGNORE INTO egg_holding_medium (id, code, created_at, updated_at) VALUES
    ('33000000-0000-7000-8000-000000000001', 'CSOF', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);
