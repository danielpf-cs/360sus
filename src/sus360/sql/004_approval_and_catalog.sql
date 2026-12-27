-- M2.3: explicit transactional release approval and release-scoped catalog foundation.
-- Apply as the database owner. Relational only: no PostGIS dependency.
-- Existing migrations 001, 002_postgis, 002a and 003 are never modified.

DO $roles$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sus360_release_approver') THEN
        CREATE ROLE sus360_release_approver NOLOGIN;
    END IF;
END
$roles$;

-- Immutable, unambiguous observation identity derived from the full approved grain.
-- Deterministic UUIDv5 over the same canonical colon-joined key used by the
-- M2.2 API (urn namespace URL), so list and detail IDs are identical and stable.
-- pgcrypto is a trusted extension in PostgreSQL >= 13 and provides digest(...,'sha1').
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE OR REPLACE FUNCTION internal_metadata.observation_uuid(
    p_release_id uuid, p_ibge7 text, p_year smallint, p_indicator_id text,
    p_territorial_role text, p_category_code text, p_method_version text)
RETURNS uuid LANGUAGE sql IMMUTABLE AS $$
    WITH h AS (
        SELECT digest(decode('6ba7b8119dad11d180b400c04fd430c8', 'hex') ||
                    convert_to(p_release_id::text || ':' || p_ibge7 || ':' || p_year::text || ':'
                        || p_indicator_id || ':' || p_territorial_role || ':'
                        || p_category_code || ':' || p_method_version, 'UTF8'), 'sha1') AS raw
    )
    SELECT (
        substring(encode(raw, 'hex') from 1 for 8) || '-' ||
        substring(encode(raw, 'hex') from 9 for 4) || '-' ||
        '5' || substring(encode(raw, 'hex') from 14 for 3) || '-' ||
        to_hex(((get_byte(raw, 8) >> 4) & 3) | 8) || substring(encode(raw, 'hex') from 18 for 3) || '-' ||
        substring(encode(raw, 'hex') from 21 for 12)
    )::uuid
    FROM h;
$$;
-- Trigger preserves M2.2 callers that insert approved rows without observation_id.
CREATE OR REPLACE FUNCTION internal_metadata.set_observation_uuid()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.observation_id IS NULL THEN
        NEW.observation_id := internal_metadata.observation_uuid(NEW.release_id, NEW.ibge7,
            NEW.year, NEW.indicator_id, NEW.territorial_role, NEW.category_code, NEW.method_version);
    END IF;
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION internal_metadata.observation_uuid(uuid,text,smallint,text,text,text,text),
    internal_metadata.set_observation_uuid() FROM PUBLIC;

DROP TRIGGER IF EXISTS approved_observations_uuid ON serving.approved_observations;
CREATE TRIGGER approved_observations_uuid BEFORE INSERT ON serving.approved_observations
    FOR EACH ROW EXECUTE FUNCTION internal_metadata.set_observation_uuid();

-- Additive metadata on releases; nullable for legacy M2.2 synthetic releases.
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS approval_evidence_sha256 text;
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS catalog_metadata_sha256 text;
ALTER TABLE serving.releases ADD COLUMN IF NOT EXISTS approver text;

DO $checks$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'releases_geo_metadata_complete') THEN
        ALTER TABLE serving.releases ADD CONSTRAINT releases_geo_metadata_complete
            CHECK (approval_evidence_sha256 IS NULL OR (
                geo_version IS NOT NULL AND btrim(geo_version) <> ''
                AND schema_version IS NOT NULL AND btrim(schema_version) <> ''
                AND manifest_sha256 IS NOT NULL AND manifest_sha256 ~ '^[0-9a-f]{64}$'
                AND catalog_metadata_sha256 IS NOT NULL
                AND catalog_metadata_sha256 ~ '^[0-9a-f]{64}$'
                AND period_start IS NOT NULL AND period_end_exclusive IS NOT NULL
                AND period_start < period_end_exclusive));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'releases_approval_hash_format') THEN
        ALTER TABLE serving.releases ADD CONSTRAINT releases_approval_hash_format
            CHECK (approval_evidence_sha256 IS NULL OR approval_evidence_sha256 ~ '^[0-9a-f]{64}$');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'releases_catalog_hash_format') THEN
        ALTER TABLE serving.releases ADD CONSTRAINT releases_catalog_hash_format
            CHECK (catalog_metadata_sha256 IS NULL OR catalog_metadata_sha256 ~ '^[0-9a-f]{64}$');
    END IF;
END
$checks$;

-- Stable public identity on approved observations; backfills any legacy rows.
ALTER TABLE serving.approved_observations ADD COLUMN IF NOT EXISTS observation_id uuid;
UPDATE serving.approved_observations SET observation_id = internal_metadata.observation_uuid(
    release_id, ibge7, year, indicator_id, territorial_role, category_code, method_version)
WHERE observation_id IS NULL;
ALTER TABLE serving.approved_observations ALTER COLUMN observation_id SET NOT NULL;
DO $checks$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'approved_observations_observation_id_key') THEN
        ALTER TABLE serving.approved_observations
            ADD CONSTRAINT approved_observations_observation_id_key UNIQUE (observation_id);
    END IF;
END
$checks$;

-- One approval per candidate, with a distinct release pointer. Uniqueness cannot be
-- placed on serving.releases(candidate_id) because legacy M2.2 fixtures share a candidate.
CREATE TABLE IF NOT EXISTS internal_metadata.approvals (
    candidate_id text PRIMARY KEY REFERENCES internal_metadata.candidates(candidate_id),
    release_id uuid NOT NULL UNIQUE REFERENCES serving.releases(release_id),
    approved_at timestamptz NOT NULL DEFAULT now(),
    approver text NOT NULL CHECK (btrim(approver) <> '' AND length(approver) <= 128),
    db_role text NOT NULL CHECK (btrim(db_role) <> ''),
    approval_evidence text NOT NULL CHECK (length(btrim(approval_evidence)) BETWEEN 10 AND 4000),
    approval_evidence_sha256 text NOT NULL CHECK (approval_evidence_sha256 ~ '^[0-9a-f]{64}$'),
    catalog_metadata_sha256 text NOT NULL CHECK (catalog_metadata_sha256 ~ '^[0-9a-f]{64}$'),
    observation_count integer NOT NULL CHECK (observation_count > 0)
);

-- Append-only audit trail; also records sanitized rejections in a separate transaction.
CREATE TABLE IF NOT EXISTS internal_metadata.approval_events (
    event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id text,
    release_id uuid REFERENCES serving.releases(release_id),
    event_type text NOT NULL CHECK (event_type IN ('approved','already_approved','rejected')),
    approver text NOT NULL CHECK (length(approver) <= 128),
    db_role text NOT NULL,
    approval_evidence_sha256 text CHECK (approval_evidence_sha256 IS NULL
        OR approval_evidence_sha256 ~ '^[0-9a-f]{64}$'),
    catalog_metadata_sha256 text CHECK (catalog_metadata_sha256 IS NULL
        OR catalog_metadata_sha256 ~ '^[0-9a-f]{64}$'),
    reason_code text CHECK (reason_code IS NULL OR reason_code ~ '^[A-Z0-9_]{1,64}$'),
    observation_count integer NOT NULL DEFAULT 0 CHECK (observation_count >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Release-scoped catalog: historical releases keep their own frozen dimensions.
CREATE TABLE IF NOT EXISTS serving.release_territories (
    release_id uuid NOT NULL REFERENCES serving.releases(release_id),
    territory_id text NOT NULL CHECK (territory_id ~ '^[A-Z0-9_-]{1,32}$'),
    name text NOT NULL CHECK (btrim(name) <> '' AND length(name) <= 200),
    level text NOT NULL CHECK (level IN ('municipality','state','country','federal_district','district')),
    parent_id text CHECK (parent_id IS NULL OR parent_id ~ '^[A-Z0-9_-]{1,32}$'),
    ibge_code text CHECK (ibge_code IS NULL OR ibge_code ~ '^[0-9]{7}$'),
    geo_version text NOT NULL CHECK (btrim(geo_version) <> ''),
    valid_from date NOT NULL,
    valid_to date CHECK (valid_to IS NULL OR valid_to > valid_from),
    PRIMARY KEY (release_id, territory_id),
    FOREIGN KEY (release_id, parent_id)
        REFERENCES serving.release_territories(release_id, territory_id)
        DEFERRABLE INITIALLY DEFERRED,
    CHECK (parent_id IS NULL OR parent_id <> territory_id),
    CHECK (level <> 'municipality' OR ibge_code IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS release_territories_navigation ON serving.release_territories
    (release_id, level, parent_id, territory_id);

CREATE TABLE IF NOT EXISTS serving.release_indicators (
    release_id uuid NOT NULL REFERENCES serving.releases(release_id),
    indicator_id text NOT NULL CHECK (indicator_id ~ '^I(?:0[1-9]|10)$'),
    method_version text NOT NULL CHECK (btrim(method_version) <> '' AND length(method_version) <= 100),
    title text NOT NULL CHECK (btrim(title) <> ''),
    description text NOT NULL CHECK (btrim(description) <> ''),
    unit text,
    formula text,
    period_kind text NOT NULL CHECK (period_kind IN ('year','month','bimester')),
    temporal_basis text,
    territorial_role text NOT NULL CHECK (territorial_role IN ('resident','service_location','declaring_entity','neutral')),
    aggregation_rule text NOT NULL CHECK (btrim(aggregation_rule) <> ''),
    categories jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(categories) = 'array'),
    approval_status text NOT NULL CHECK (approval_status IN ('approved','not_approved')),
    limitations jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(limitations) = 'array'),
    PRIMARY KEY (release_id, indicator_id, method_version),
    CHECK (approval_status = 'not_approved' OR (
        btrim(unit) <> '' AND btrim(formula) <> '' AND btrim(temporal_basis) <> ''))
);
CREATE INDEX IF NOT EXISTS release_indicators_status ON serving.release_indicators
    (release_id, approval_status, indicator_id, method_version);

CREATE TABLE IF NOT EXISTS serving.release_sources (
    release_id uuid NOT NULL REFERENCES serving.releases(release_id),
    source_id text NOT NULL CHECK (source_id ~ '^[A-Z0-9_-]{1,32}$'),
    agency text NOT NULL CHECK (btrim(agency) <> ''),
    dataset text NOT NULL CHECK (btrim(dataset) <> ''),
    url text NOT NULL CHECK (url ~ '^https?://'),
    attribution text NOT NULL CHECK (btrim(attribution) <> ''),
    terms_status text NOT NULL CHECK (terms_status IN ('approved','pending','restricted')),
    license text,
    PRIMARY KEY (release_id, source_id)
);

CREATE TABLE IF NOT EXISTS serving.release_source_snapshots (
    release_id uuid NOT NULL,
    snapshot_id uuid NOT NULL,
    source_id text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    acquired_at timestamptz NOT NULL,
    source_partition text NOT NULL CHECK (btrim(source_partition) <> ''),
    input_role text NOT NULL CHECK (input_role IN ('geography','population','beds')),
    PRIMARY KEY (release_id, snapshot_id),
    FOREIGN KEY (release_id, source_id) REFERENCES serving.release_sources(release_id, source_id),
    UNIQUE (release_id, input_role, source_partition, sha256)
);

CREATE TABLE IF NOT EXISTS serving.release_coverage (
    release_id uuid NOT NULL REFERENCES serving.releases(release_id),
    indicator_id text NOT NULL,
    year smallint NOT NULL,
    scope text NOT NULL CHECK (btrim(scope) <> ''),
    policy text NOT NULL CHECK (btrim(policy) <> ''),
    expected_count integer NOT NULL CHECK (expected_count >= 0),
    eligible_count integer NOT NULL CHECK (eligible_count >= 0),
    valid_count integer NOT NULL CHECK (valid_count >= 0),
    missing_count integer NOT NULL CHECK (missing_count >= 0),
    suppressed_count integer NOT NULL CHECK (suppressed_count >= 0),
    PRIMARY KEY (release_id, indicator_id, year),
    CHECK (valid_count + missing_count + suppressed_count = eligible_count),
    CHECK (eligible_count <= expected_count)
);

-- Public read boundary: only these views are granted to the API reader role.
CREATE OR REPLACE VIEW serving.public_territories AS
    SELECT release_id, territory_id, name, level, parent_id, ibge_code,
           geo_version, valid_from, valid_to
    FROM serving.release_territories;
CREATE OR REPLACE VIEW serving.public_indicators AS
    SELECT release_id, indicator_id, method_version, title, description, unit, formula,
           period_kind, temporal_basis, territorial_role, aggregation_rule, categories,
           approval_status, limitations
    FROM serving.release_indicators;
CREATE OR REPLACE VIEW serving.public_sources AS
    SELECT s.release_id, s.source_id, s.agency, s.dataset, s.url, s.attribution,
           s.terms_status, s.license,
           (SELECT p.snapshot_id FROM serving.release_source_snapshots p
            WHERE p.release_id = s.release_id AND p.source_id = s.source_id
            ORDER BY p.acquired_at DESC, p.snapshot_id DESC LIMIT 1) AS latest_approved_snapshot
    FROM serving.release_sources s;
CREATE OR REPLACE VIEW serving.public_source_snapshots AS
    SELECT release_id, snapshot_id, source_id, sha256, acquired_at, source_partition, input_role
    FROM serving.release_source_snapshots;
CREATE OR REPLACE VIEW serving.public_release_coverage AS
    SELECT release_id, indicator_id, year, scope, policy, expected_count, eligible_count,
           valid_count, missing_count, suppressed_count
    FROM serving.release_coverage;
CREATE OR REPLACE VIEW serving.public_observation_detail AS
    SELECT observation_id, release_id, ibge7, year, indicator_id, territorial_role,
           category_code, method_version, value, numerator, denominator, value_status,
           reason_code, reference_date, unit, temporal_basis, evidence
    FROM serving.approved_observations;

-- Revoke only from the new role and PUBLIC; keep loader and existing reader grants intact.
REVOKE ALL ON ALL TABLES IN SCHEMA internal_metadata, serving FROM PUBLIC, sus360_release_approver;

GRANT USAGE ON SCHEMA internal_metadata, serving TO sus360_release_approver;
GRANT EXECUTE ON FUNCTION internal_metadata.observation_uuid(uuid,text,smallint,text,text,text,text),
    internal_metadata.set_observation_uuid() TO sus360_release_approver;
GRANT SELECT ON internal_metadata.candidates, internal_metadata.candidate_observations,
    internal_metadata.candidate_lineage, internal_metadata.candidate_coverage
    TO sus360_release_approver;
GRANT SELECT, INSERT ON internal_metadata.approvals, internal_metadata.approval_events
    TO sus360_release_approver;
GRANT SELECT, INSERT ON serving.releases, serving.approved_observations,
    serving.release_territories, serving.release_indicators, serving.release_sources,
    serving.release_source_snapshots, serving.release_coverage TO sus360_release_approver;
GRANT SELECT, INSERT, UPDATE ON serving.current_release TO sus360_release_approver;

GRANT SELECT ON serving.public_territories, serving.public_indicators, serving.public_sources,
    serving.public_source_snapshots, serving.public_release_coverage,
    serving.public_observation_detail TO sus360_api_reader;
