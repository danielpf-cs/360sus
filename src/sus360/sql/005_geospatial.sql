-- M2.5: candidate isolation and immutable approved IBGE geography versions.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='sus360_geo_loader') THEN
        CREATE ROLE sus360_geo_loader NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='sus360_geo_approver') THEN
        CREATE ROLE sus360_geo_approver NOLOGIN;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS internal_metadata.geo_candidates (
    candidate_id text PRIMARY KEY CHECK (candidate_id ~ '^[0-9a-f]{64}$'),
    geo_version text NOT NULL UNIQUE CHECK (btrim(geo_version) <> ''),
    source_version text NOT NULL CHECK (source_version='2024'),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    manifest jsonb NOT NULL,
    feature_count integer NOT NULL CHECK (feature_count > 0),
    status text NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate','approved','rejected')),
    created_at timestamptz NOT NULL DEFAULT now(),
    approved_at timestamptz,
    approval_evidence text,
    approver text,
    CHECK ((status='approved') = (approved_at IS NOT NULL)),
    CHECK (status <> 'approved' OR (btrim(coalesce(approval_evidence,'')) <> '' AND btrim(coalesce(approver,'')) <> ''))
);

CREATE TABLE IF NOT EXISTS internal_metadata.geo_candidate_geometries (
    candidate_id text NOT NULL REFERENCES internal_metadata.geo_candidates(candidate_id),
    geo_version text NOT NULL,
    territory_id text NOT NULL,
    territory_level text NOT NULL CHECK (territory_level IN ('country','state','municipality')),
    parent_id text,
    territory_name text NOT NULL CHECK (btrim(territory_name) <> ''),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    feature_sha256 text NOT NULL CHECK (feature_sha256 ~ '^[0-9a-f]{64}$'),
    geom public.geometry(MultiPolygon,4326) NOT NULL,
    geom_low public.geometry(MultiPolygon,4326) NOT NULL,
    geom_medium public.geometry(MultiPolygon,4326) NOT NULL,
    geom_high public.geometry(MultiPolygon,4326) NOT NULL,
    PRIMARY KEY (candidate_id,territory_id),
    UNIQUE (candidate_id,geo_version,territory_id),
    FOREIGN KEY (candidate_id,parent_id)
        REFERENCES internal_metadata.geo_candidate_geometries(candidate_id,territory_id)
        DEFERRABLE INITIALLY DEFERRED,
    CHECK ((territory_level='country' AND territory_id='BR' AND parent_id IS NULL)
        OR (territory_level='state' AND territory_id ~ '^[0-9]{2}$'
            AND parent_id IS NOT NULL AND parent_id='BR')
        OR (territory_level='municipality' AND territory_id ~ '^[0-9]{7}$'
            AND parent_id IS NOT NULL AND parent_id ~ '^[0-9]{2}$'
            AND left(territory_id,2)=parent_id)),
    CHECK (public.ST_IsValid(geom) AND NOT public.ST_IsEmpty(geom)),
    CHECK (public.ST_IsValid(geom_low) AND NOT public.ST_IsEmpty(geom_low)),
    CHECK (public.ST_IsValid(geom_medium) AND NOT public.ST_IsEmpty(geom_medium)),
    CHECK (public.ST_IsValid(geom_high) AND NOT public.ST_IsEmpty(geom_high))
);

CREATE TABLE IF NOT EXISTS serving.geography_versions (
    geo_version text PRIMARY KEY CHECK (btrim(geo_version) <> ''),
    candidate_id text NOT NULL UNIQUE REFERENCES internal_metadata.geo_candidates(candidate_id),
    source_version text NOT NULL CHECK (source_version='2024'),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    attribution text NOT NULL CHECK (btrim(attribution) <> ''),
    license_uri text NOT NULL CHECK (license_uri ~ '^https://'),
    approval_evidence text NOT NULL CHECK (length(btrim(approval_evidence)) >= 20),
    approver text NOT NULL CHECK (btrim(approver) <> ''),
    approved_at timestamptz NOT NULL,
    feature_count integer NOT NULL CHECK (feature_count > 0)
);

CREATE TABLE IF NOT EXISTS serving.territory_geometries (
    geo_version text NOT NULL REFERENCES serving.geography_versions(geo_version),
    territory_id text NOT NULL,
    territory_level text NOT NULL CHECK (territory_level IN ('country','state','municipality')),
    parent_id text,
    territory_name text NOT NULL CHECK (btrim(territory_name) <> ''),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    feature_sha256 text NOT NULL CHECK (feature_sha256 ~ '^[0-9a-f]{64}$'),
    geom public.geometry(MultiPolygon,4326) NOT NULL,
    geom_low public.geometry(MultiPolygon,4326) NOT NULL,
    geom_medium public.geometry(MultiPolygon,4326) NOT NULL,
    geom_high public.geometry(MultiPolygon,4326) NOT NULL,
    PRIMARY KEY (geo_version,territory_id),
    FOREIGN KEY (geo_version,parent_id)
        REFERENCES serving.territory_geometries(geo_version,territory_id)
        DEFERRABLE INITIALLY DEFERRED,
    CHECK ((territory_level='country' AND territory_id='BR' AND parent_id IS NULL)
        OR (territory_level='state' AND territory_id ~ '^[0-9]{2}$'
            AND parent_id IS NOT NULL AND parent_id='BR')
        OR (territory_level='municipality' AND territory_id ~ '^[0-9]{7}$'
            AND parent_id IS NOT NULL AND parent_id ~ '^[0-9]{2}$'
            AND left(territory_id,2)=parent_id)),
    CHECK (public.ST_IsValid(geom) AND NOT public.ST_IsEmpty(geom)),
    CHECK (public.ST_IsValid(geom_low) AND NOT public.ST_IsEmpty(geom_low)),
    CHECK (public.ST_IsValid(geom_medium) AND NOT public.ST_IsEmpty(geom_medium)),
    CHECK (public.ST_IsValid(geom_high) AND NOT public.ST_IsEmpty(geom_high))
);

CREATE INDEX IF NOT EXISTS territory_geometries_parent_idx
    ON serving.territory_geometries(geo_version,territory_level,parent_id,territory_id);
CREATE INDEX IF NOT EXISTS territory_geometries_geom_gist
    ON serving.territory_geometries USING gist(geom);
CREATE OR REPLACE VIEW serving.public_geography_versions AS
    SELECT geo_version,source_version,manifest_sha256,attribution,license_uri,approved_at,feature_count
    FROM serving.geography_versions;
CREATE OR REPLACE VIEW serving.public_territory_geometries AS
    SELECT geo_version,territory_id,territory_level,parent_id,territory_name,source_sha256,
           feature_sha256,geom,geom_low,geom_medium,geom_high
    FROM serving.territory_geometries;

REVOKE ALL ON internal_metadata.geo_candidates,internal_metadata.geo_candidate_geometries
    FROM PUBLIC,sus360_api_reader,sus360_loader_writer,sus360_release_approver;
REVOKE ALL ON serving.geography_versions,serving.territory_geometries
    FROM PUBLIC,sus360_loader_writer,sus360_release_approver,sus360_api_reader;
GRANT USAGE ON SCHEMA internal_metadata TO sus360_geo_loader,sus360_geo_approver;
GRANT USAGE ON SCHEMA serving TO sus360_geo_approver,sus360_api_reader;
GRANT SELECT,INSERT ON internal_metadata.geo_candidates,internal_metadata.geo_candidate_geometries
    TO sus360_geo_loader;
GRANT SELECT ON internal_metadata.geo_candidates,internal_metadata.geo_candidate_geometries
    TO sus360_geo_approver;
GRANT UPDATE(status,approved_at,approval_evidence,approver)
    ON internal_metadata.geo_candidates TO sus360_geo_approver;
GRANT SELECT,INSERT ON serving.geography_versions,serving.territory_geometries
    TO sus360_geo_approver;
GRANT SELECT ON serving.public_geography_versions,serving.public_territory_geometries
    TO sus360_api_reader;

COMMENT ON TABLE internal_metadata.geo_candidates IS
    'Private M2.5 geography candidates. API reader has no privilege on this table.';
COMMENT ON TABLE serving.territory_geometries IS
    'Immutable approved geography version. Public reads are granted only through public view.';
