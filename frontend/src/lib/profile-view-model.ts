import type { Definition, GeoVersion, Observation, Profile, Release, ReleaseList, Territory } from "@/lib/api";
import type { Navigation } from "@/lib/map-data";

export type CatalogState = "pending" | "error" | "ready" | "unavailable";
export type TerritoryIdentity =
  | { status: "pending" }
  | { status: "error" }
  | { status: "unavailable" }
  | { status: "invalid"; level: "state" | "municipality" }
  | { status: "valid"; territory: Pick<Territory, "id" | "name" | "level">; state?: Territory; municipality?: Territory };

export function resolveTerritoryIdentity(
  navigation: Navigation,
  stateCatalogState: CatalogState,
  states: Territory[] = [],
  municipalityCatalogState: CatalogState = "pending",
  municipalities: Territory[] = [],
): TerritoryIdentity {
  if (!navigation.state) return { status: "valid", territory: { id: "BR", name: "Brasil", level: "country" } };
  if (stateCatalogState === "pending") return { status: "pending" };
  if (stateCatalogState === "error") return { status: "error" };
  if (stateCatalogState === "unavailable") return { status: "unavailable" };
  const state = states.find((item) => item.id === navigation.state && item.level === "state");
  if (!state) return { status: "invalid", level: "state" };
  if (!navigation.municipality) return { status: "valid", territory: state, state };
  if (municipalityCatalogState === "pending") return { status: "pending" };
  if (municipalityCatalogState === "error") return { status: "error" };
  const municipality = municipalities.find((item) => item.id === navigation.municipality);
  if (!municipality || municipality.level !== "municipality" || municipality.parent_id !== state.id) {
    return { status: "invalid", level: "municipality" };
  }
  return { status: "valid", territory: municipality, state, municipality };
}

export type GeographyResolution =
  | { status: "loading" }
  | { status: "error"; error: Error }
  | { status: "unavailable" }
  | { status: "ready"; version: GeoVersion; refreshError?: Error };

export function resolveGeographyVersion(input: {
  loading: boolean;
  error?: Error | null;
  data?: GeoVersion[];
  preferred?: string | null;
}): GeographyResolution {
  if (input.data) {
    const version = input.data.find((item) => item.geo_version === input.preferred) ?? input.data[0];
    if (!version) return { status: "unavailable" };
    return { status: "ready", version, ...(input.error ? { refreshError: input.error } : {}) };
  }
  if (input.loading) return { status: "loading" };
  if (input.error) return { status: "error", error: input.error };
  return { status: "unavailable" };
}

export function shouldLoadTerritoryCatalog(geography: GeographyResolution): geography is Extract<GeographyResolution, { status: "ready" }> {
  return geography.status === "ready";
}

export function identityRetryTarget(geography: GeographyResolution): "geographies" | "territories" {
  return shouldLoadTerritoryCatalog(geography) ? "territories" : "geographies";
}

export async function retryTerritoryIdentityQueries(
  geography: GeographyResolution,
  retryGeographies: () => Promise<unknown>,
  retryTerritories: () => Promise<unknown>,
): Promise<"geographies" | "territories"> {
  if (identityRetryTarget(geography) === "geographies") {
    await retryGeographies();
    return "geographies";
  }
  await retryTerritories();
  return "territories";
}

export function completeReleaseYears(periodStart: string, periodEndExclusive: string): number[] {
  const first = Number(periodStart.slice(0, 4));
  const last = Number(periodEndExclusive.slice(0, 4));
  if (!Number.isFinite(first) || !Number.isFinite(last) || last < first) return [];
  return Array.from({ length: last - first + 1 }, (_, offset) => first + offset)
    .filter((year) => periodStart <= `${year}-01-01` && periodEndExclusive >= `${year + 1}-01-01`);
}

export type ReleaseResolution =
  | { status: "loading" }
  | { status: "error"; error: Error }
  | { status: "empty" }
  | { status: "ready"; release: Release; refreshError?: Error };

export function resolveCurrentRelease(input: { loading: boolean; error?: Error | null; data?: ReleaseList }): ReleaseResolution {
  if (!input.data && input.loading) return { status: "loading" };
  if (!input.data && input.error) return { status: "error", error: input.error };
  if (!input.data) return { status: "loading" };
  if (input.data.current_release_id === null) return { status: "empty" };
  const release = input.data.data.find((item) => item.id === input.data?.current_release_id);
  if (!release) return { status: "error", error: new Error("O release atual não consta na lista retornada pela API.") };
  return { status: "ready", release, ...(input.error ? { refreshError: input.error } : {}) };
}

export function isProfileScopeNotApproved(error: unknown): boolean {
  return error !== null && typeof error === "object" && "status" in error && "code" in error
    && error.status === 409 && error.code === "SCOPE_NOT_APPROVED";
}

export function profileObservationsForTerritory(profile: Profile | undefined, releaseId: string, territoryId: string): Observation[] | null {
  if (!profile) return null;
  if (profile.release_id !== releaseId || profile.data.territory.id !== territoryId) return null;
  return profile.data.observations.filter((item) => item.territory_id === territoryId);
}

export function observationForSnapshot(
  profile: Profile | undefined,
  expected: { releaseId: string; territoryId: string; indicator: Definition; year: number },
): Observation | null {
  const observations = profileObservationsForTerritory(profile, expected.releaseId, expected.territoryId);
  if (!observations) return null;
  return observations.find((item) => item.indicator_id === expected.indicator.id
    && item.method_version === expected.indicator.method_version
    && item.period.kind === "year"
    && item.period.start === `${expected.year}-01-01`
    && item.period.end_exclusive === `${expected.year + 1}-01-01`) ?? null;
}

export function releasePeriodLabel(periodStart: string, periodEndExclusive: string): string {
  return `${periodStart} a ${periodEndExclusive} (fim exclusivo)`;
}

export function observationYearLabel(observation: Observation): string {
  return observation.period.start.slice(0, 4);
}

export function canLoadTerritoryHistory(input: { expanded: boolean; territoryAuthorized: boolean; hasRelease: boolean }): boolean {
  return input.expanded && input.territoryAuthorized && input.hasRelease;
}

