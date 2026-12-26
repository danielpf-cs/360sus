-- Optional extension for future versioned, homologated municipal boundaries.
CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA public;
CREATE TABLE IF NOT EXISTS internal_metadata.territory_geometry (
    geometry_version text NOT NULL,
    ibge7 text NOT NULL CHECK (ibge7 ~ '^[0-9]{7}$'),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    geom public.geometry(MultiPolygon,4674) NOT NULL,
    PRIMARY KEY (geometry_version,ibge7),
    CHECK (public.ST_IsValid(geom) AND NOT public.ST_IsEmpty(geom))
);
CREATE INDEX IF NOT EXISTS territory_geometry_gist ON internal_metadata.territory_geometry USING gist(geom);
REVOKE ALL ON internal_metadata.territory_geometry FROM PUBLIC,sus360_api_reader,sus360_loader_writer;
