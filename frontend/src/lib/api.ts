export type Release = {
  id: string;
  approved_at: string;
  geo_version: string;
  schema_version: string;
  manifest_sha256: string;
  period_start: string;
  period_end_exclusive: string;
};
export type Page = { next_cursor: string | null; limit: number };
export type ReleaseList = { current_release_id: string | null; data: Release[]; page: Page };
export type GeoVersion = { geo_version: string; source_version: string; manifest_sha256: string; attribution: string; license_uri: string; approved_at: string; feature_count: number };
export type GeoVersions = { data: GeoVersion[] };
export type Territory = { id: string; name: string; level: "country" | "state" | "municipality"; parent_id: string | null; source_sha256: string; feature_sha256: string };
export type GeoTerritories = { geo_version: string; data: Territory[] };
export type IndicatorCategory = { code: string; label: string };
export type Definition = { id: string; method_version: string; title: string; description: string; unit: string; formula: string; period_kind: "year" | "month" | "bimester"; temporal_basis: string; territorial_role: "resident" | "service_location" | "declaring_entity" | "neutral"; aggregation_rule: string; categories: IndicatorCategory[]; approval_status: "approved" | "not_approved"; limitations: string[] };
export type DefinitionList = { release_id: string; data: Definition[]; page: Page };
export type Coverage = { expected: number; eligible: number; valid: number; missing: number; suppressed: number; scope: string; policy: string; fraction_of_expected: string | null };
export type Evidence = { source_id: string; source_partition: string; snapshot_id: string; artifact_sha256: string; row_locator: string; retrieved_at: string };
export type Observation = { id: string | null; territory_id: string; indicator_id: string; method_version: string; period: { kind: "year" | "month" | "bimester"; start: string; end_exclusive: string; temporal_basis: string }; territorial_role: Definition["territorial_role"]; category_code: string; unit: string; value: string | null; numerator: string | null; denominator: string | null; status: "observed" | "missing" | "not_applicable" | "provisional" | "suppressed" | "invalid"; reason_code: string | null; reference_date: string | null; coverage: Coverage | null; evidence: Evidence[]; limitations: string[] };
export type Profile = { release_id: string; data: { territory: Territory; observations: Observation[]; unapproved_indicator_ids: string[] } };
export type ObservationList = { release_id: string; data: Observation[]; page: Page };
export type Source = { id: string; agency: string; dataset: string; url: string; attribution: string; terms_status: "approved" | "pending" | "restricted"; license: string | null; latest_approved_snapshot: string | null };
export type SourceList = { release_id: string; data: Source[]; page: Page };
export type MapCell = { territory_id: string; value: string | null; status: "observed" | "missing" | "not_applicable" | "provisional" | "suppressed" | "invalid"; reason_code: string | null; observation_id: string | null };
export type MapResponse = { release_id: string; data: { definition: Definition; coverage: { expected: number; eligible: number; valid: number; missing: number }; geometry: { geo_version: string; format: "geojson" | "pmtiles"; url: string; sha256: string; join_key: "territory_id"; level: string }; cells: MapCell[] } };
export type FeatureProperties = { territory_id: string; name?: string; level?: string; [key: string]: string | number | boolean | null | undefined };
export type Feature = { type: "Feature"; id: string; properties: FeatureProperties; geometry: GeoJSON.Geometry };
export type FeatureCollection = { type: "FeatureCollection"; features: Feature[]; geo_version?: string };
export type Problem = { code?: string; title?: string; detail?: string; status?: number };

export class ApiError extends Error {
  constructor(message: string, readonly status?: number, readonly code?: string) {
    super(message);
    this.name = "ApiError";
  }
}

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api/backend${path}`, { signal, headers: { Accept: "application/json, application/geo+json" } });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError("A API não respondeu. Confira se o backend local está ativo.");
  }
  if (!response.ok) {
    let problem: Problem = {};
    try { problem = await response.json() as Problem; } catch { /* keep the HTTP status */ }
    throw new ApiError(problem.detail ?? `A API respondeu HTTP ${response.status}.`, response.status, problem.code);
  }
  return response.json() as Promise<T>;
}

export const api = {
  releases: (signal?: AbortSignal) => get<ReleaseList>("/v1/releases?limit=100", signal),
  indicators: (releaseId: string, signal?: AbortSignal) => get<DefinitionList>(`/v1/indicators?release_id=${encodeURIComponent(releaseId)}&limit=200`, signal),
  geographies: (signal?: AbortSignal) => get<GeoVersions>("/v1/geographies", signal),
  territories: (version: string, level: Territory["level"], parentId?: string, signal?: AbortSignal,
    search?: string, limit?: number) => {
    const params = new URLSearchParams({ level });
    if (parentId) params.set("parent_id", parentId);
    if (search) params.set("search", search);
    if (limit !== undefined) params.set("limit", String(limit));
    return get<GeoTerritories>(`/v1/geographies/${encodeURIComponent(version)}/territories?${params}`, signal);
  },
  features: (version: string, level: Territory["level"], parentId?: string, signal?: AbortSignal, simplification?: "low" | "medium" | "high") => {
    const params = new URLSearchParams({ level, simplification: level === "municipality" ? simplification ?? "low" : "medium" });
    if (parentId) params.set("parent_id", parentId);
    return get<FeatureCollection>(`/v1/geographies/${encodeURIComponent(version)}/features?${params}`, signal);
  },
  profile: (releaseId: string, territoryId: string, year: number, signal?: AbortSignal) =>
    get<Profile>(`/v1/territories/${encodeURIComponent(territoryId)}/profile?release_id=${encodeURIComponent(releaseId)}&year=${year}`, signal),
  observations: (releaseId: string, territoryId: string, definition: Definition, categoryCode: string, yearFrom: number, yearTo: number, signal?: AbortSignal) => {
    const params = new URLSearchParams({ release_id: releaseId, territory_id: territoryId, indicator_id: definition.id, method_version: definition.method_version, category_code: categoryCode, year_from: String(yearFrom), year_to: String(yearTo), period_kind: "year", limit: "200" });
    return get<ObservationList>(`/v1/observations?${params}`, signal);
  },
  sources: (releaseId: string, signal?: AbortSignal) => get<SourceList>(`/v1/sources?release_id=${encodeURIComponent(releaseId)}&limit=200`, signal),
  map: (releaseId: string, indicatorId: string, methodVersion: string, year: number, signal?: AbortSignal) => {
    const params = new URLSearchParams({ release_id: releaseId, indicator_id: indicatorId, method_version: methodVersion, year: String(year), scope_id: "two_municipality_pilot", level: "municipality" });
    return get<MapResponse>(`/v1/maps?${params}`, signal);
  },
  mapFeatures: async (url: string, expectedSha256: string, signal?: AbortSignal) => {
    if (!url.startsWith("/v1/geographies/")) throw new ApiError("Manifesto geométrico fora da API configurada.");
    let response: Response;
    try { response = await fetch(`/api/backend${url}`, { signal, headers: { Accept: "application/geo+json" } }); }
    catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") throw error;
      throw new ApiError("A API não respondeu ao carregar as geometrias.");
    }
    if (!response.ok) throw new ApiError(`A API respondeu HTTP ${response.status} ao carregar as geometrias.`, response.status);
    const bytes = await response.arrayBuffer();
    const digest = await crypto.subtle.digest("SHA-256", bytes);
    const actual = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
    if (actual !== expectedSha256) throw new ApiError("O hash das geometrias não corresponde ao manifesto.");
    try {
      const payload = JSON.parse(new TextDecoder().decode(bytes)) as FeatureCollection;
      if (payload.type !== "FeatureCollection" || !Array.isArray(payload.features) || payload.features.some((feature) => feature.type !== "Feature" || typeof feature.id !== "string" || typeof feature.properties?.territory_id !== "string" || !feature.geometry || typeof feature.geometry.type !== "string")) {
        throw new ApiError("A resposta geográfica não corresponde ao contrato GeoJSON.");
      }
      return payload;
    } catch (error) {
      if (error instanceof ApiError) throw error;
      throw new ApiError("A resposta geográfica não contém GeoJSON válido.");
    }
  },
};
