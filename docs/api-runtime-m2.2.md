# M2.2 — API REST runtime

## Implemented surface

| Route | Runtime behavior |
|---|---|
| `GET /health/live` | Process liveness; no database query. |
| `GET /health/ready` | Checks serving database and current approved release. Returns 503 when either is absent. |
| `GET /v1/releases` | Approved releases ordered by `approved_at DESC, release_id DESC`; bounded, signed keyset cursor. |
| `GET /v1/releases/{release_id}` | Metadata for an approved release only; unknown or non-approved IDs both return 404. |
| `GET /v1/observations` | Annual approved observations for a release, territory, indicator and optional role/category/method filters. |

Errors use `application/problem+json`, stable domain codes, generated request IDs and no SQL, credential or stack information. Input validation is bounded by the OpenAPI contract where applicable. Cursor payloads are HMAC-authenticated and bound to route filters and page size. Set a stable random `SUS360_API_CURSOR_SECRET` in every process. SQL values are always passed as parameters.

## Read boundary and database setup

The API connection sets role `sus360_api_reader`, uses a session default of read-only transactions, and has a pool maximum of four connections. The reader role has `SELECT` only on `serving.public_releases` and `serving.public_observations`. Repositories contain no queries to `internal_metadata`, candidate tables, base approval tables or arbitrary SQL. A deployment login must be a member of `sus360_api_reader`; the API DSN must not belong to the database owner or loader.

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

Migration `003_api_public_views.sql` adds public contract metadata to approved release/observation tables and creates a read-only observation view. It does not create or approve a release and does not read candidate data. Existing approved rows lacking the new metadata fail closed at API serialization. The serving model presently has no approval workflow, so normal local state has no approved releases and readiness remains 503.

## Model gaps and intentional contract limits

The approved schema in M2.1 contains only releases and observations. It has no approved territory dimension, indicator definitions, source catalog, coverage records, geometry manifest or stable observation ID column. For that reason this runtime does not fabricate those responses or expose the corresponding planned routes: territories, indicator catalog/detail, territory profile, comparisons, rankings, maps, sources, observation detail and agent analysis. An ID absent from approved rows cannot be used to reveal a private candidate. Observed rows with no approved evidence fail closed.

The observation table has an integer `year` only. This runtime supports `period_kind=year` and a maximum ten-year inclusive interval. Month and bimester are not stored and are not served. Values and components are serialized with fixed-point Decimal strings, so zero remains distinct from NULL. `coverage` is null because approved coverage is not modeled yet; evidence is returned only from the approved observation's `evidence` JSON field.

Territory IDs currently map to the approved observation's seven-digit `ibge7` value because a separate release-scoped territory ID dimension does not exist. A territory is reported as unknown when no approved observation for it exists in the selected release; this is a limitation compared with the planned release geography catalog. Indicator existence is likewise determined only from approved observation rows. A valid territory/indicator pair with no matching years returns an empty list.

The planned full contract remains at `docs/openapi-v0.1.json`; it describes future operations and is not the runtime OpenAPI document. Runtime Swagger is generated at `/docs`. The monthly/bimonthly periods and blocked operations are the documented contract divergences for this stage.

## Tests and verification

Unit tests cover release selection, unknown release/territory/indicator, invalid periods, cursor tampering/filter mismatch, parameterized SQL, zero and Decimal precision, problem response/OpenAPI contracts, and failure sanitization. The PostgreSQL test is guarded by `SUS360_TEST_DSN`. It requires a fresh disposable database and inserts only one synthetic release and one synthetic observation, checks the API role's private-schema denial, and removes the synthetic rows.

Local verification in this implementation environment:

- `.venv/bin/python -m unittest discover -s tests -b`: **113 tests passed, 8 skipped** (the 8 serving integration tests require `SUS360_TEST_DSN`).
- API-specific tests: **12 passed**.
- Runtime OpenAPI parsed and passed JSON Schema structural validation. Python compilation and the benchmark CLI help check passed.
- The complete migration and API integration tests were not executed: Docker is installed but access to its daemon was denied, and no disposable PostgreSQL DSN was supplied. A loopback HTTP probe was also blocked by the sandbox's socket permission. No existing database, volume or credential was changed.

## Benchmark

`scripts/benchmark_api.py` sends sequential HTTP requests to `/v1/releases` and, when given `--release-id`, `/v1/observations`. It reports request count, arithmetic mean, nearest-rank P50/P95/P99, HTTP statuses and error rate. It records Python/platform and the user-supplied data-volume description. Timings include client/network overhead, have no warm-up, do not measure concurrency, and are not production capacity evidence.

No successful local benchmark result is available: this environment has no running PostgreSQL service or approved synthetic release, and the sandbox denied loopback sockets, so the principal successful endpoint path could not be timed honestly. Run the command in the README after preparing an isolated disposable approved fixture; include the complete JSON output, DB/PostgreSQL version and fixture row count in any published benchmark report. The fixture must never be inserted into the normal development or real-data database.
