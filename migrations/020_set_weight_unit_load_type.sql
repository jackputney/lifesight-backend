-- 020: freeze weight_unit and load_type on set logs and personal records.
-- Contract: docs/CLIENT_CONTRACT.md § Workout set units and load (FROZEN).
--
-- weight_unit is per-set, non-null, 'lb' | 'kg'; weight stays the number
-- exactly as entered, in that unit (no canonical-unit normalization).
-- load_type is per-set, non-null:
--   external            barbell/dumbbell/machine load; weight may be NULL
--                       when the load was not captured (legacy voice rows)
--   bodyweight          no external load; weight must be NULL
--   weighted_bodyweight bodyweight plus added load; weight required
--   assistance          machine/band assist; weight is the positive assist
--                       magnitude and is required
-- Backfill: every pre-existing row is 'lb' / 'external' — the pre-freeze
-- data was unitless gym-bar logging where NULL meant "load not captured".

ALTER TABLE set_logs
    ADD COLUMN IF NOT EXISTS weight_unit TEXT NOT NULL DEFAULT 'lb',
    ADD COLUMN IF NOT EXISTS load_type   TEXT NOT NULL DEFAULT 'external';

ALTER TABLE set_logs
    DROP CONSTRAINT IF EXISTS set_logs_weight_unit_chk;
ALTER TABLE set_logs
    ADD CONSTRAINT set_logs_weight_unit_chk CHECK (weight_unit IN ('lb', 'kg'));

ALTER TABLE set_logs
    DROP CONSTRAINT IF EXISTS set_logs_load_type_chk;
ALTER TABLE set_logs
    ADD CONSTRAINT set_logs_load_type_chk CHECK (
        load_type IN ('external', 'bodyweight', 'weighted_bodyweight', 'assistance')
    );

ALTER TABLE set_logs
    DROP CONSTRAINT IF EXISTS set_logs_load_weight_chk;
ALTER TABLE set_logs
    ADD CONSTRAINT set_logs_load_weight_chk CHECK (
        (load_type <> 'bodyweight' OR weight IS NULL)
        AND (
            load_type NOT IN ('weighted_bodyweight', 'assistance')
            OR weight IS NOT NULL
        )
    );

-- PRs compare across units on a kg-equivalent basis; the stored weight
-- stays exactly as entered, in weight_unit.
ALTER TABLE personal_records
    ADD COLUMN IF NOT EXISTS weight_unit TEXT NOT NULL DEFAULT 'lb';

ALTER TABLE personal_records
    DROP CONSTRAINT IF EXISTS personal_records_weight_unit_chk;
ALTER TABLE personal_records
    ADD CONSTRAINT personal_records_weight_unit_chk CHECK (
        weight_unit IN ('lb', 'kg')
    );
