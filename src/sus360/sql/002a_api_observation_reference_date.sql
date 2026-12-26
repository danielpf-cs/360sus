-- approved_observations in migration 001 does not contain reference_date,
-- although the API view in migration 003 exposes it. Keep it nullable because
-- the source model only defines reference dates for some indicator methods.
ALTER TABLE serving.approved_observations
    ADD COLUMN IF NOT EXISTS reference_date date;

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema='serving' AND table_name='approved_observations'
          AND column_name='reference_date' AND data_type='date'
    ) THEN
        RAISE EXCEPTION 'serving.approved_observations.reference_date must have SQL type date';
    END IF;
END
$migration$;
