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
