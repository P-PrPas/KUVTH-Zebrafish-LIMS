-- =============================================================================
-- Optional master data seed (SRS section 12 "Initial Setup", steps I3–I4).
--
-- This is NOT a migration.  Migrations define structure; this file loads the
-- lab's starting reference data so nobody has to type it on day one.  Run it
-- once against a fresh database, then let the lab maintain these rows through
-- the UI.
--
-- Values are the distinct values found in the customer's existing spreadsheets,
-- already normalised (trailing spaces stripped, 'Disscard' spelling fixed).
-- No experimental data is imported — that is explicitly out of scope (Q10).
--
-- Safe to re-run: every statement is guarded by a NOT EXISTS check.
-- =============================================================================

INSERT INTO site (id, code, name, active, created_at, updated_at)
SELECT * FROM (VALUES
    ('10000000-0000-7000-8000-000000000001', 'KU',  'Kasetsart University',    TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('10000000-0000-7000-8000-000000000002', 'MSU', 'Michigan State University', TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00')
) AS v(id, code, name, active, created_at, updated_at)
WHERE NOT EXISTS (SELECT 1 FROM site WHERE site.code = v.code);

INSERT INTO operator (id, site_id, name, active, created_at, updated_at)
SELECT * FROM (VALUES
    ('20000000-0000-7000-8000-000000000001', '10000000-0000-7000-8000-000000000001', 'Jan',  TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('20000000-0000-7000-8000-000000000002', '10000000-0000-7000-8000-000000000001', 'June', TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('20000000-0000-7000-8000-000000000003', '10000000-0000-7000-8000-000000000001', 'Bee',  TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('20000000-0000-7000-8000-000000000004', '10000000-0000-7000-8000-000000000001', 'Toon', TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00')
) AS v(id, site_id, name, active, created_at, updated_at)
WHERE NOT EXISTS (SELECT 1 FROM operator WHERE operator.name = v.name);

-- A parent programme keeps related experiment batches together in the current
-- experiment-group model.  It is reference data, not an individual run.
INSERT INTO experiment_group (id, code, name, description, active, created_at, updated_at)
SELECT * FROM (VALUES
    ('25000000-0000-7000-8000-000000000001', 'SCNT_CLONING', 'SCNT cloning programme',
     'Parent group for related SCNT cloning experiment batches.', TRUE,
     TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00')
) AS v(id, code, name, description, active, created_at, updated_at)
WHERE NOT EXISTS (SELECT 1 FROM experiment_group WHERE experiment_group.code_norm = LOWER(TRIM(v.code)));

INSERT INTO donor_strain (id, code, created_at, updated_at)
SELECT v.id, v.code, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'
FROM (VALUES
    ('31000000-0000-7000-8000-000000000001', 'AB'),
    ('31000000-0000-7000-8000-000000000002', 'TU'),
    ('31000000-0000-7000-8000-000000000003', 'NHGRI')
) AS v(id, code)
ON CONFLICT (code_norm) DO NOTHING;

-- Three strains x two preparations.  batch_code is left NULL here; the lab
-- adds dated cell batches (e.g. 'AB240426_e48h') as they prepare them.
INSERT INTO donor_cell_line (id, strain_id, strain, preparation, batch_code, active, created_at, updated_at)
SELECT v.id, s.id, s.code, v.preparation, v.batch_code, v.active, v.created_at, v.updated_at FROM (VALUES
    ('30000000-0000-7000-8000-000000000001', 'AB',    'DISSOCIATED', NULL::varchar, TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('30000000-0000-7000-8000-000000000002', 'AB',    'CHUNKS',      NULL::varchar, TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('30000000-0000-7000-8000-000000000003', 'TU',    'DISSOCIATED', NULL::varchar, TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('30000000-0000-7000-8000-000000000004', 'TU',    'CHUNKS',      NULL::varchar, TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('30000000-0000-7000-8000-000000000005', 'NHGRI', 'DISSOCIATED', NULL::varchar, TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('30000000-0000-7000-8000-000000000006', 'NHGRI', 'CHUNKS',      NULL::varchar, TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00')
) AS v(id, strain, preparation, batch_code, active, created_at, updated_at)
JOIN donor_strain s ON s.code_norm = LOWER(TRIM(v.strain))
ON CONFLICT (strain_norm, preparation_norm, batch_code_norm) DO NOTHING;

INSERT INTO treatment_group (id, code, name, arm_type, active, created_at, updated_at)
SELECT * FROM (VALUES
    ('40000000-0000-7000-8000-000000000001', 'CONTROL',          'SCNT control',              'SCNT',             TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('40000000-0000-7000-8000-000000000002', 'RK701',            'SCNT + RK701',              'SCNT',             TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('40000000-0000-7000-8000-000000000003', 'NATURAL_BREEDING', 'Natural breeding control',  'NATURAL_BREEDING', TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00'),
    ('40000000-0000-7000-8000-000000000004', 'IVF',              'IVF control',               'IVF',              TRUE, TIMESTAMP '2026-01-01 00:00:00', TIMESTAMP '2026-01-01 00:00:00')
) AS v(id, code, name, arm_type, active, created_at, updated_at)
WHERE NOT EXISTS (SELECT 1 FROM treatment_group WHERE treatment_group.code = v.code);

-- Reference classes only. Each lot is recorded separately when its identity is known.
INSERT INTO recipient_egg_breed (id, code, created_at, updated_at) VALUES
    ('32000000-0000-7000-8000-000000000001', 'TAB Taiwan', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
    ('32000000-0000-7000-8000-000000000002', 'Long Fin', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT (code_norm) DO NOTHING;
INSERT INTO egg_holding_medium (id, code, created_at, updated_at) VALUES
    ('33000000-0000-7000-8000-000000000001', 'CSOF', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT (code_norm) DO NOTHING;
