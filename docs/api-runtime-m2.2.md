# M2.2 — API REST runtime

## Implemented surface

| Route | Runtime behavior |
|---|---|
| `GET /health/live` | Process liveness; no database query. |
| `GET /health/ready` | Checks serving database and current approved release. Returns 503 when either is absent. |
| `GET /v1/releases` | Approved releases ordered by `approved_at DESC, release_id DESC`; bounded, signed keyset cursor. |
| `GET /v1/releases/{release_id}` | Metadata for an approved release only; unknown or non-approved IDs both return 404. |
| `GET /v1/observations` | Annual approved observations for a release, territory, indicator and optional role/category/method filters. |

Errors use `application/problem+json`, stable domain codes, generated request IDs and no SQL, credential or stack information. Input validation is bounded by the OpenAPI contract where applicable. Cursor payloads are HMAC-authenticated, use compact UTF-8 JSON and bind a SHA-256 digest of normalized filters and page size. Observation positions omit category (fixed by the filter) and omit method version when that filter is fixed. Without a method filter, approved method versions over 100 characters fail closed with a sanitized 503; this bounds the remaining keyset component. Approved rows with missing `unit` or `temporal_basis`, invalid method/category length, invalid territorial role or invalid evidence also fail closed with a domain 503 instead of reaching response serialization. Set a stable random `SUS360_API_CURSOR_SECRET` in every process. SQL values are always passed as parameters.

## Read boundary and database setup

The API connection sets role `sus360_api_reader`, uses a session default of read-only transactions, and has a pool maximum of four connections. Waiting for a pool slot is bounded by `SUS360_API_POOL_ACQUIRE_TIMEOUT`; creating a new PostgreSQL connection has its own `SUS360_API_CONNECT_TIMEOUT` budget. The API queries only `serving.public_releases` and `serving.public_observations`. The reader role also retains `SELECT` on the legacy `serving.current_observations` view granted by migration 001 (approved rows of the current release only), with no access to candidate or metadata tables. Repositories contain no queries to `internal_metadata`, candidate tables, base approval tables or arbitrary SQL. A deployment login must be a member of `sus360_api_reader`; the API DSN must not belong to the database owner or loader.

Run the versioned migrations with the existing database owner before starting the API:

```bash
sus360-serving migrate
```

Create the login separately while connected as the database owner. In `psql`, use `\password` so the password is prompted rather than stored in shell history, then grant only the reader role:

```sql
CREATE ROLE sus360_api_login LOGIN;
GRANT sus360_api_reader TO sus360_api_login;
```

Set `SUS360_DATABASE_URL` to that login's DSN for the API process. Do not reuse the owner DSN used for migration or the loader DSN used for candidate ingestion.

The migration runner applies `001`, optional `002_postgis`, `002a_api_observation_reference_date`, then `003_api_public_views`. Migration 002a adds nullable `reference_date date`, which the original approved-observation table omitted although the API view and repository require it. Migration 003 adds the remaining public contract fields and views. Neither migration creates or approves a release or reads candidate data. The 003 file and checksum remain unchanged; 002a is idempotent for existing databases, including one where 003 was already recorded. Readiness, release listing/detail and observation requests use the same service validation for release metadata: nonempty versions, a lowercase SHA-256 manifest and an increasing date interval. An incomplete release returns a sanitized 503 on all these paths. Invalid evidence returns a domain 503 instead of reaching response serialization. The serving model presently has no approval workflow, so normal local state has no approved releases and readiness remains 503.

## Model gaps and intentional contract limits

The approved schema in M2.1 contains only releases and observations. It has no approved territory dimension, indicator definitions, source catalog, coverage records, geometry manifest or stable observation ID column. For that reason this runtime does not fabricate those responses or expose the corresponding planned routes: territories, indicator catalog/detail, territory profile, comparisons, rankings, maps, sources, observation detail and agent analysis. An ID absent from approved rows cannot be used to reveal a private candidate. Observed rows with no approved evidence fail closed.

The observation table has an integer `year` only. This runtime supports `period_kind=year` and a maximum ten-year inclusive interval. Month and bimester are not stored and are not served. Values and components are serialized with fixed-point Decimal strings, so zero remains distinct from NULL. `coverage` is null because approved coverage is not modeled yet; evidence is returned only from the approved observation's `evidence` JSON field.

Territory IDs currently map to the approved observation's seven-digit `ibge7` value because a separate release-scoped territory ID dimension does not exist. A territory is reported as unknown when no approved observation for it exists in the selected release; this is a limitation compared with the planned release geography catalog. Indicator existence is likewise determined only from approved observation rows. A valid territory/indicator pair with no matching years returns an empty list.

The planned full contract remains at `docs/openapi-v0.1.json`; it describes future operations and is not the runtime OpenAPI document. Runtime Swagger is generated at `/docs`. The monthly/bimonthly periods and blocked operations are the documented contract divergences for this stage.

## Tests and verification

Unit tests cover release selection and incomplete metadata, unknown release/territory/indicator, invalid periods, cursor tampering/filter mismatch and maximum BMP/supplementary Unicode filters, parameterized SQL, zero and Decimal precision, HTTP response-model validation, invalid-evidence sanitization, pool recovery/shutdown, installation extras, OpenAPI contracts and failure sanitization. PostgreSQL integration tests are guarded by `SUS360_TEST_DSN`. They require a fresh disposable database and insert synthetic candidates, approved fixture releases and observations, exercise TestClient through the API lifespan, check observation and release pagination, read-only role enforcement on the pool's own connection, and remove their synthetic rows.

Local verification in the M2.2 finalization:

- Environment: Python 3.14.10, FastAPI 0.168.5, Starlette 1.11.2, Pydantic 2.14.4, httpx2 2.18.2, psycopg 3.3.11, uvicorn 0.58.0; disposable rootless Podman containers (`postgres:16-alpine` 16.16 and `postgis/postgis:16-3.7`), never the principal database.
- `.venv/bin/python -m unittest discover -s tests -b -v` with `SUS360_TEST_DSN` pointing at a fresh disposable PostGIS database and `SUS360_TEST_POSTGIS=1`: **128 passed, 0 skipped**. The same suite on plain PostgreSQL 16.16: **128 passed, 1 skipped** (`test_postgis_geometry_scaffold`, which requires PostGIS).
- Migration paths verified on fresh disposable databases: with PostGIS (`001`, `002_postgis`, `002a`, `003`), without PostGIS (`001`, `002a`, `003`), upgrade from a registered `001` to `002a` + `003`, and repeat runs returning empty `applied` (checksums unchanged).
- Live uvicorn process with a dedicated `sus360_api_login` member of `sus360_api_reader` answered `/health/live` 200, `/health/ready` 200 and `/v1/releases` 200 against the synthetic approved fixture.

## Benchmark

`scripts/benchmark_api.py` sends sequential HTTP requests to `/v1/releases` and, when given `--release-id`, `/v1/observations`. It reports request count, arithmetic mean, nearest-rank P50/P95/P99, HTTP statuses and error rate. It records Python/platform and the user-supplied data-volume description. Timings include client/network overhead, have no warm-up, do not measure concurrency, and are not production capacity evidence.

Measured local benchmark (disposable `postgres:16-alpine` 16.16, dedicated `sus360_api_login`, `SUS360_API_POOL_MAX=4`, `SUS360_API_STATEMENT_TIMEOUT_MS=2000`, uvicorn on `127.0.0.1:8099`, 100 sequential requests per endpoint, no warm-up, timings include client/network overhead):

- Fixture: 24,000 synthetic approved observations (2 territories × 3 indicators × 10 years × 400 method versions), 1 approved release with complete metadata, 1 evidence item per row; `evidence` SQL/JSON body included in every `/v1/observations` response (limit=50).
- `/v1/releases?limit=20`: P50 **2.679 ms**, P95 **3.733 ms**, P99 **4.218 ms**, mean **2.908 ms**, **0 errors** (100 × 200).
- `/v1/observations` (release synthetic, territory `5208707`, `I07`, 2024, limit=50): P50 **5.934 ms**, P95 **9.122 ms**, P99 **11.204 ms**, mean **6.242 ms**, **0 errors** (100 × 200).
- Nearest-rank percentile (`ceil(n*p)-1`), error rate 0.0 for both endpoints. Single-process sequential measurement on a local loopback socket; not production capacity evidence. Fixture inserted only in the disposable benchmark database and never in the principal database.
