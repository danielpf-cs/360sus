-- Add the public contract fields to approved serving records. These columns are
-- intentionally nullable for any pre-existing release; the API fails closed
-- until an approved workflow provides complete metadata.
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS geo_version text;
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS schema_version text;
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS manifest_sha256 text;
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS period_start date;
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS period_end_exclusive date;

ALTER TABLE serving.approved_observations ADD COLUMN IF NOT EXISTS unit text;
ALTER TABLE serving.approved_observations ADD COLUMN IF NOT EXISTS temporal_basis text;
ALTER TABLE serving.approved_observations ADD COLUMN IF NOT EXISTS evidence jsonb NOT NULL DEFAULT '[]'::jsonb;

CREATE OR REPLACE VIEW serving.public_releases AS
    SELECT r.release_id,r.approved_at,coalesce(c.release_id=r.release_id,false) AS is_current,
           r.geo_version,r.schema_version,r.manifest_sha256,r.period_start,r.period_end_exclusive
    FROM serving.releases r LEFT JOIN serving.current_release c ON true;

CREATE OR REPLACE VIEW serving.public_observations AS
    SELECT release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,
           value,numerator,denominator,value_status,reason_code,reference_date,unit,temporal_basis,evidence
    FROM serving.approved_observations;

REVOKE ALL ON serving.public_releases,serving.public_observations FROM PUBLIC,sus360_loader_writer;
GRANT SELECT ON serving.public_releases,serving.public_observations TO sus360_api_reader;
