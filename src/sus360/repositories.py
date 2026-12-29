"""Parameterized queries against approved serving views only."""
from uuid import UUID

from .database import ReadPool


class ServingRepository:
    def __init__(self, pool: ReadPool):
        self.pool = pool

    def current_release_id(self):
        row = self.current_release()
        return row[0] if row else None

    def current_release(self):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT release_id,approved_at,geo_version,schema_version,
                manifest_sha256,period_start,period_end_exclusive
                FROM serving.public_releases WHERE is_current LIMIT 1""").fetchone()

    def list_releases(self, limit: int, before: tuple | None):
        sql = """SELECT release_id,approved_at,geo_version,schema_version,manifest_sha256,
                         period_start,period_end_exclusive,is_current
                  FROM serving.public_releases"""
        params: list = []
        if before:
            sql += " WHERE (approved_at,release_id) < (%s,%s)"
            params.extend(before)
        sql += " ORDER BY approved_at DESC,release_id DESC LIMIT %s"
        params.append(limit + 1)
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def get_release(self, release_id: UUID):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT release_id,approved_at,geo_version,schema_version,
                manifest_sha256,period_start,period_end_exclusive FROM serving.public_releases
                WHERE release_id=%s""", (release_id,)).fetchone()

    def has_release(self, release_id: UUID):
        with self.pool.connection() as conn:
            return conn.execute("SELECT 1 FROM serving.public_releases WHERE release_id=%s", (release_id,)).fetchone() is not None

    def has_territory(self, release_id: UUID, territory_id: str):
        with self.pool.connection() as conn:
            return conn.execute("SELECT 1 FROM serving.public_observations WHERE release_id=%s AND ibge7=%s LIMIT 1",
                                (release_id, territory_id)).fetchone() is not None

    def has_indicator(self, release_id: UUID, indicator_id: str):
        with self.pool.connection() as conn:
            return conn.execute("SELECT 1 FROM serving.public_observations WHERE release_id=%s AND indicator_id=%s LIMIT 1",
                                (release_id, indicator_id)).fetchone() is not None

    def list_observations(self, release_id, territory_id, indicator_id, year_from, year_to,
                          method_version, category_code, territorial_role, after, limit):
        clauses = ["release_id=%s", "ibge7=%s", "indicator_id=%s", "year BETWEEN %s AND %s", "category_code=%s"]
        params = [release_id, territory_id, indicator_id, year_from, year_to, category_code]
        if method_version is not None:
            clauses.append("method_version=%s"); params.append(method_version)
        if territorial_role is not None:
            clauses.append("territorial_role=%s"); params.append(territorial_role)
        if after is not None:
            clauses.append("(year,territorial_role,category_code,method_version) > (%s,%s,%s,%s)")
            params.extend(after)
        sql = """SELECT release_id,ibge7,year,indicator_id,territorial_role,category_code,
                    method_version,value,numerator,denominator,value_status,reason_code
                    ,reference_date,unit,temporal_basis,evidence
                 FROM serving.public_observations WHERE """ + " AND ".join(clauses) + \
              " ORDER BY year,territorial_role,category_code,method_version LIMIT %s"
        params.append(limit + 1)
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def indicator_approval_status(self, release_id: UUID, indicator_id: str,
                                  method_version: str | None = None):
        with self.pool.connection() as conn:
            rows = conn.execute("""SELECT method_version,approval_status
                FROM serving.public_indicators
                WHERE release_id=%s AND indicator_id=%s""",
                (release_id, indicator_id)).fetchall()
            if not rows:
                return None  # M2.2 legacy release: preserve observation-based behavior.
            if method_version is not None:
                for version, status in rows:
                    if version == method_version:
                        return status
                return "unknown"
            if any(status == "approved" for _, status in rows):
                return "approved"
            return "not_approved"

    def _page(self, view: str, columns: str, order: str, release_id: UUID,
              clauses: list[str], params: list, after, limit: int):
        sql = f"SELECT {columns} FROM serving.{view} WHERE release_id=%s"
        args = [release_id]
        if clauses:
            sql += " AND " + " AND ".join(clauses)
            args.extend(params)
        if after is not None:
            sql += f" AND ({order}) > ({','.join(['%s'] * len(after))})"
            args.extend(after)
        sql += f" ORDER BY {order} LIMIT %s"
        args.append(limit + 1)
        with self.pool.connection() as conn:
            return conn.execute(sql, args).fetchall()

    def list_territories(self, release_id: UUID, *, level: str | None, parent_id: str | None,
                         search: str | None, after, limit: int):
        columns = ("territory_id,name,level,parent_id,ibge_code,geo_version,valid_from,valid_to")
        clauses, params = [], []
        if level is not None:
            clauses.append("level=%s"); params.append(level)
        if parent_id is not None:
            clauses.append("parent_id=%s"); params.append(parent_id)
        if search is not None:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(r"name ILIKE %s ESCAPE '\'")
            params.append("%" + escaped + "%")
        return self._page("public_territories", columns, "territory_id",
                          release_id, clauses, params, after, limit)

    def get_territory(self, release_id: UUID, territory_id: str):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT territory_id,name,level,parent_id,ibge_code,
                geo_version,valid_from,valid_to FROM serving.public_territories
                WHERE release_id=%s AND territory_id=%s""", (release_id, territory_id)).fetchone()

    def list_indicators(self, release_id: UUID, *, after, limit: int):
        columns = ("indicator_id,method_version,title,description,unit,formula,period_kind,"
                   "temporal_basis,territorial_role,aggregation_rule,categories,approval_status,limitations")
        return self._page("public_indicators", columns, "indicator_id,method_version",
                          release_id, [], [], after, limit)

    def get_indicator(self, release_id: UUID, indicator_id: str, method_version: str | None):
        sql = """SELECT indicator_id,method_version,title,description,unit,formula,period_kind,
            temporal_basis,territorial_role,aggregation_rule,categories,approval_status,limitations
            FROM serving.public_indicators WHERE release_id=%s AND indicator_id=%s"""
        params = [release_id, indicator_id]
        if method_version is not None:
            sql += " AND method_version=%s"
            params.append(method_version)
        sql += " ORDER BY approval_status,method_version DESC LIMIT 1"
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchone()

    def list_sources(self, release_id: UUID, *, after, limit: int):
        columns = ("source_id,agency,dataset,url,attribution,terms_status,license,latest_approved_snapshot")
        return self._page("public_sources", columns, "source_id",
                          release_id, [], [], after, limit)

    def get_observation_detail(self, release_id: UUID, observation_id: UUID):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT observation_id,release_id,ibge7,year,indicator_id,
                territorial_role,category_code,method_version,value,numerator,denominator,
                value_status,reason_code,reference_date,unit,temporal_basis,evidence
                FROM serving.public_observation_detail WHERE release_id=%s AND observation_id=%s""",
                (release_id, observation_id)).fetchone()

    def list_profile_observations(self, release_id: UUID, territory_id: str, year: int):
        """Return one territory/year in one query, with its release coverage."""
        with self.pool.connection() as conn:
            return conn.execute("""SELECT o.release_id,o.ibge7,o.year,o.indicator_id,
                o.territorial_role,o.category_code,o.method_version,o.value,o.numerator,
                o.denominator,o.value_status,o.reason_code,o.reference_date,o.unit,
                o.temporal_basis,o.evidence,c.expected_count,c.eligible_count,c.valid_count,
                c.missing_count,c.suppressed_count,c.scope,c.policy
                FROM serving.public_observation_detail o
                LEFT JOIN serving.public_release_coverage c
                  ON c.release_id=o.release_id AND c.indicator_id=o.indicator_id AND c.year=o.year
                WHERE o.release_id=%s AND o.ibge7=%s AND o.year=%s
                ORDER BY o.indicator_id,o.method_version,o.territorial_role,o.category_code""",
                (release_id, territory_id, year)).fetchall()

    def list_territories_by_ids(self, release_id: UUID, territory_ids: list[str]):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT territory_id,name,level,parent_id,ibge_code,
                geo_version,valid_from,valid_to FROM serving.public_territories
                WHERE release_id=%s AND territory_id=ANY(%s)""",
                (release_id, territory_ids)).fetchall()

    def indicator_definitions(self, release_id: UUID, indicator_id: str | None = None):
        sql = """SELECT indicator_id,method_version,title,description,unit,formula,period_kind,
            temporal_basis,territorial_role,aggregation_rule,categories,approval_status,limitations
            FROM serving.public_indicators WHERE release_id=%s"""
        params: list = [release_id]
        if indicator_id is not None:
            sql += " AND indicator_id=%s"
            params.append(indicator_id)
        sql += " ORDER BY indicator_id,method_version"
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def list_comparison_observations(self, release_id: UUID, territory_ids: list[str],
                                     indicator_id: str, year: int, method_version: str,
                                     category_code: str, territorial_role: str | None):
        sql = """SELECT o.release_id,o.ibge7,o.year,o.indicator_id,o.territorial_role,
            o.category_code,o.method_version,o.value,o.numerator,o.denominator,o.value_status,
            o.reason_code,o.reference_date,o.unit,o.temporal_basis,o.evidence,
            c.expected_count,c.eligible_count,c.valid_count,c.missing_count,c.suppressed_count,
            c.scope,c.policy
            FROM serving.public_observation_detail o
            LEFT JOIN serving.public_release_coverage c
              ON c.release_id=o.release_id AND c.indicator_id=o.indicator_id AND c.year=o.year
            WHERE o.release_id=%s AND o.ibge7=ANY(%s) AND o.indicator_id=%s AND o.year=%s
              AND o.method_version=%s AND o.category_code=%s"""
        params: list = [release_id, territory_ids, indicator_id, year, method_version, category_code]
        if territorial_role is not None:
            sql += " AND o.territorial_role=%s"
            params.append(territorial_role)
        sql += " ORDER BY o.ibge7,o.territorial_role,o.category_code,o.method_version"
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def release_coverage(self, release_id: UUID, indicator_id: str, year: int, scope: str | None = None):
        sql = """SELECT expected_count,eligible_count,valid_count,missing_count,
            suppressed_count,scope,policy FROM serving.public_release_coverage
            WHERE release_id=%s AND indicator_id=%s AND year=%s"""
        params: list = [release_id, indicator_id, year]
        if scope is not None:
            sql += " AND scope=%s"
            params.append(scope)
        sql += " ORDER BY scope LIMIT 2"
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def list_ranking_observations(self, release_id: UUID, indicator_id: str,
                                  method_version: str, year: int, category_code: str,
                                  territorial_role: str, scope: str, level: str):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT o.release_id,o.ibge7,o.year,o.indicator_id,
                o.territorial_role,o.category_code,o.method_version,o.value,o.numerator,
                o.denominator,o.value_status,o.reason_code,o.reference_date,o.unit,
                o.temporal_basis,o.evidence,c.expected_count,c.eligible_count,c.valid_count,
                c.missing_count,c.suppressed_count,c.scope,c.policy
                FROM serving.public_observation_detail o
                JOIN serving.public_territories t
                  ON t.release_id=o.release_id AND t.territory_id=o.ibge7
                JOIN serving.public_release_coverage c
                  ON c.release_id=o.release_id AND c.indicator_id=o.indicator_id AND c.year=o.year
                WHERE o.release_id=%s AND o.indicator_id=%s AND o.method_version=%s
                  AND o.year=%s AND o.category_code=%s AND o.territorial_role=%s
                  AND c.scope=%s AND t.level=%s
                ORDER BY o.ibge7""",
                (release_id, indicator_id, method_version, year, category_code,
                 territorial_role, scope, level)).fetchall()

    def list_geography_versions(self):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT geo_version,source_version,manifest_sha256,attribution,
                license_uri,approved_at,feature_count FROM serving.public_geography_versions
                ORDER BY approved_at DESC,geo_version""").fetchall()

    def geography_capability_available(self) -> bool:
        """Check relation presence without hiding connection/permission errors."""
        with self.pool.connection() as conn:
            row = conn.execute("""SELECT to_regclass('serving.public_geography_versions') IS NOT NULL
                AND to_regclass('serving.public_territory_geometries') IS NOT NULL""").fetchone()
            return bool(row and row[0])

    def get_geography_version(self, geo_version: str):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT geo_version,source_version,manifest_sha256,attribution,
                license_uri,approved_at,feature_count FROM serving.public_geography_versions
                WHERE geo_version=%s""", (geo_version,)).fetchone()

    def list_geography_territories(self, geo_version: str, level: str, parent_id: str | None,
                                   search: str | None = None, limit: int | None = None):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT geo_version,territory_id,territory_level,parent_id,
                territory_name,source_sha256,feature_sha256 FROM serving.public_territory_geometries
                WHERE geo_version=%s AND territory_level=%s AND (%s::text IS NULL OR parent_id=%s)
                  AND (%s::text IS NULL OR
                    translate(lower(territory_name),'áàâãäåéèêëíìîïóòôõöúùûüç','aaaaaaeeeeiiiiooooouuuuc')
                    ILIKE translate(lower(%s),'áàâãäåéèêëíìîïóòôõöúùûüç','aaaaaaeeeeiiiiooooouuuuc') ESCAPE E'\\\\')
                ORDER BY territory_name,territory_id LIMIT %s::integer""",
                (geo_version, level, parent_id, parent_id, search, search, limit)).fetchall()

    def list_geography_features(self, geo_version: str, level: str, parent_id: str | None,
                                simplification: str, territory_ids: list[str] | None = None):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT territory_id,territory_level,parent_id,territory_name,
                ST_AsGeoJSON(CASE %s::text WHEN 'original' THEN geom WHEN 'low' THEN geom_low
                    WHEN 'medium' THEN geom_medium ELSE geom_high END,9,0) AS geojson
                FROM serving.public_territory_geometries
                WHERE geo_version=%s AND territory_level=%s AND (%s::text IS NULL OR parent_id=%s)
                  AND (%s::text[] IS NULL OR territory_id=ANY(%s::text[]))
                ORDER BY territory_id""",
                (simplification, geo_version, level, parent_id, parent_id,
                 territory_ids, territory_ids)).fetchall()

    def list_map_observations(self, release_id: UUID, indicator_id: str, method_version: str,
                              year: int, category_code: str, territorial_role: str,
                              scope: str, level: str):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT o.observation_id,o.release_id,o.ibge7,o.year,o.indicator_id,
                o.territorial_role,o.category_code,o.method_version,o.value,o.numerator,o.denominator,
                o.value_status,o.reason_code,o.reference_date,o.unit,o.temporal_basis,o.evidence
                FROM serving.public_observation_detail o
                JOIN serving.public_territories t
                  ON t.release_id=o.release_id AND t.territory_id=o.ibge7
                JOIN serving.public_release_coverage c
                  ON c.release_id=o.release_id AND c.indicator_id=o.indicator_id AND c.year=o.year
                WHERE o.release_id=%s AND o.indicator_id=%s AND o.method_version=%s AND o.year=%s
                  AND o.category_code=%s AND o.territorial_role=%s AND c.scope=%s AND t.level=%s
                ORDER BY o.ibge7""",
                (release_id, indicator_id, method_version, year, category_code,
                 territorial_role, scope, level)).fetchall()
