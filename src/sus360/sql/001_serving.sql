-- Apply as dedicated database owner; this is not a release approval.
DO $roles$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sus360_loader_writer') THEN
        CREATE ROLE sus360_loader_writer NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sus360_api_reader') THEN
        CREATE ROLE sus360_api_reader NOLOGIN;
    END IF;
END
$roles$;
CREATE SCHEMA IF NOT EXISTS internal_metadata;
CREATE SCHEMA IF NOT EXISTS serving;
REVOKE ALL ON SCHEMA internal_metadata, serving FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE TABLE IF NOT EXISTS internal_metadata.candidates (
    candidate_id text PRIMARY KEY CHECK (candidate_id ~ '^[0-9a-f]{64}$'),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    manifest jsonb NOT NULL CHECK (manifest->>'publication_status' IS NOT DISTINCT FROM 'not_approved'),
    loaded_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS internal_metadata.candidate_observations (
    candidate_id text NOT NULL REFERENCES internal_metadata.candidates(candidate_id),
    ibge7 text NOT NULL CHECK (ibge7 IN ('5208707','3170206')),
    year smallint NOT NULL CHECK (year=2024),
    indicator_id text NOT NULL CHECK (indicator_id IN ('I01','I06','I07')),
    territorial_role text NOT NULL CHECK ((indicator_id='I01' AND territorial_role='resident') OR
        (indicator_id IN ('I06','I07') AND territorial_role='service_location')),
    category_code text NOT NULL CHECK (category_code='all'),
    method_version text NOT NULL CHECK (method_version='pilot-gold-v1'),
    value numeric(28,8), numerator numeric(28,8), denominator numeric(28,8),
    reference_date date,
    value_status text NOT NULL CHECK (value_status IN ('missing','provisional')),
    reason_code text NOT NULL,
    silver_bundle_id text NOT NULL CHECK (silver_bundle_id ~ '^[0-9a-f]{64}$'),
    lineage_key text NOT NULL CHECK (lineage_key ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (candidate_id,ibge7,year,indicator_id,territorial_role,category_code,method_version),
    UNIQUE (candidate_id,lineage_key),
    CHECK ((value_status='missing' AND value IS NULL AND numerator IS NULL AND denominator IS NULL
            AND reason_code='INPUT_MISSING' AND reference_date IS NULL)
        OR (value_status='provisional' AND value IS NOT NULL AND value >= 0
            AND reason_code='EXTERNAL_RECONCILIATION_PENDING')),
    CHECK (value IS NULL OR value != 'NaN'::numeric),
    CHECK (numerator IS NULL OR numerator != 'NaN'::numeric),
    CHECK (denominator IS NULL OR denominator != 'NaN'::numeric),
    CHECK (indicator_id!='I01' OR value IS NULL OR (value>0 AND reference_date IS NOT NULL)),
    CHECK (indicator_id='I07' OR (numerator IS NULL AND denominator IS NULL)),
    CHECK (indicator_id!='I07' OR value IS NULL OR
        (numerator IS NOT NULL AND numerator>=0 AND denominator IS NOT NULL AND denominator>0))
);
CREATE TABLE IF NOT EXISTS internal_metadata.candidate_lineage (
    candidate_id text NOT NULL,
    lineage_key text NOT NULL,
    input_role text NOT NULL CHECK (input_role IN ('geography','population','beds')),
    source_partition text NOT NULL,
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (candidate_id,lineage_key,input_role),
    FOREIGN KEY (candidate_id,lineage_key)
        REFERENCES internal_metadata.candidate_observations(candidate_id,lineage_key),
    CHECK ((input_role='geography' AND source_partition IN ('municipalities-uf-31','municipalities-uf-52'))
        OR (input_role='population' AND source_partition='population-2024-pilot')
        OR (input_role='beds' AND source_partition='beds-2024'))
);
CREATE TABLE IF NOT EXISTS internal_metadata.candidate_coverage (
    candidate_id text NOT NULL REFERENCES internal_metadata.candidates(candidate_id),
    indicator_id text NOT NULL CHECK (indicator_id IN ('I01','I06','I07')),
    year smallint NOT NULL CHECK (year=2024),
    scope text NOT NULL CHECK (scope='two_municipality_pilot'),
    expected_count integer NOT NULL CHECK (expected_count=2),
    eligible_count integer NOT NULL CHECK (eligible_count=expected_count),
    provisional_count integer NOT NULL CHECK (provisional_count>=0),
    missing_count integer NOT NULL CHECK (missing_count>=0),
    approved_count integer NOT NULL CHECK (approved_count=0),
    PRIMARY KEY (candidate_id,indicator_id,year),
    CHECK (provisional_count+missing_count=eligible_count)
);

-- Future approval workflow writes separate tables; the loader cannot write them.
-- No migration or application code inserts approved rows or switches this pointer.
CREATE TABLE IF NOT EXISTS serving.releases (
    release_id uuid PRIMARY KEY,
    candidate_id text NOT NULL REFERENCES internal_metadata.candidates(candidate_id),
    approved_at timestamptz NOT NULL,
    approval_evidence text NOT NULL CHECK (length(trim(approval_evidence))>0)
);
CREATE TABLE IF NOT EXISTS serving.approved_observations (
    release_id uuid NOT NULL REFERENCES serving.releases(release_id),
    ibge7 text NOT NULL CHECK (ibge7 ~ '^[0-9]{7}$'),
    year smallint NOT NULL,
    indicator_id text NOT NULL,
    territorial_role text NOT NULL,
    category_code text NOT NULL,
    method_version text NOT NULL,
    value numeric(28,8),
    numerator numeric(28,8),
    denominator numeric(28,8),
    value_status text NOT NULL CHECK (value_status IN ('observed','missing')),
    reason_code text,
    PRIMARY KEY (release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version),
    CHECK ((value_status='observed' AND value IS NOT NULL AND value!='NaN'::numeric)
        OR (value_status='missing' AND value IS NULL AND numerator IS NULL AND denominator IS NULL
            AND reason_code IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS approved_indicator_lookup ON serving.approved_observations
    (release_id,indicator_id,year,territorial_role,category_code,ibge7);
CREATE TABLE IF NOT EXISTS serving.current_release (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    release_id uuid NOT NULL REFERENCES serving.releases(release_id)
);
CREATE OR REPLACE VIEW serving.public_releases AS
    SELECT r.release_id,r.approved_at,coalesce(c.release_id=r.release_id,false) AS is_current
    FROM serving.releases r LEFT JOIN serving.current_release c ON true;
CREATE OR REPLACE VIEW serving.current_observations AS
    SELECT o.* FROM serving.approved_observations o
    JOIN serving.current_release c USING (release_id);

REVOKE ALL ON ALL TABLES IN SCHEMA internal_metadata,serving FROM PUBLIC,sus360_api_reader,sus360_loader_writer;
GRANT USAGE ON SCHEMA internal_metadata TO sus360_loader_writer;
GRANT SELECT,INSERT ON internal_metadata.candidates,internal_metadata.candidate_observations,
    internal_metadata.candidate_lineage,internal_metadata.candidate_coverage TO sus360_loader_writer;
GRANT USAGE ON SCHEMA serving TO sus360_api_reader;
GRANT SELECT ON serving.public_releases,serving.current_observations TO sus360_api_reader;
