import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { ApiError, type Definition, type GeoVersion, type Observation, type ObservationList, type Profile, type Release, type ReleaseList, type Source, type Territory } from "@/lib/api";
import { GeographyRetryButton, HistoricalObservationPanel, HistoricalSeries, IndicatorCard, TerritoryHeader, TerritoryProfile } from "@/components/territory-profile";
import { historicalObservationQueryKey, profileSnapshotQueryKey } from "@/lib/profile-data";
import { canLoadTerritoryHistory, completeReleaseYears, identityRetryTarget, isProfileScopeNotApproved, observationForSnapshot, observationYearLabel, profileObservationsForTerritory, releasePeriodLabel, resolveCurrentRelease, resolveGeographyVersion, resolveTerritoryIdentity, retryTerritoryIdentityQueries } from "@/lib/profile-view-model";

const release: Release = { id: "rel-1", approved_at: "2025-01-01T00:00:00Z", geo_version: "geo-1", schema_version: "1", manifest_sha256: "hash", period_start: "2024-03-01", period_end_exclusive: "2024-12-01" };
const state: Territory = { id: "52", name: "Goiás", level: "state", parent_id: "BR", source_sha256: "s", feature_sha256: "f" };
const municipality: Territory = { id: "5208707", name: "Goiânia", level: "municipality", parent_id: "52", source_sha256: "s", feature_sha256: "f" };
const otherState: Territory = { ...state, id: "53", name: "Distrito Federal" };
const geo: GeoVersion = { geo_version: "geo-1", source_version: "source-1", manifest_sha256: "hash", attribution: "IBGE", license_uri: "https://example.invalid/license", approved_at: "2025-01-01T00:00:00Z", feature_count: 5601 };
const definition: Definition = { id: "I02", method_version: "v1", title: "Indicador de teste", description: "Descrição", unit: "pessoas", formula: "x", period_kind: "year", temporal_basis: "annual", territorial_role: "resident", aggregation_rule: "none", categories: [{ code: "all", label: "Total" }], approval_status: "approved", limitations: [] };
function observation(year: number, options: Partial<Observation> = {}): Observation {
  return { id: `${year}`, territory_id: municipality.id, indicator_id: definition.id, method_version: definition.method_version, period: { kind: "year", start: `${year}-01-01`, end_exclusive: `${year + 1}-01-01`, temporal_basis: "annual" }, territorial_role: "resident", category_code: "all", unit: "pessoas", value: "0", numerator: null, denominator: null, status: "observed", reason_code: null, reference_date: null, coverage: null, evidence: [], limitations: [], ...options };
}
function profile(rows: Observation[], overrides: Partial<Profile> = {}): Profile {
  return { release_id: release.id, data: { territory: municipality, observations: rows, unapproved_indicator_ids: [] }, ...overrides };
}

describe("M3.3 CR33 review regressions", () => {
  it("CR33-01: map snapshot keys and value selection require exact release, territory, indicator, method and full annual bounds", () => {
    expect(profileSnapshotQueryKey(release.id, municipality.id, 2023)).not.toEqual(profileSnapshotQueryKey(release.id, municipality.id, 2024));
    const exact = profile([observation(2024)]);
    const expected = { releaseId: release.id, territoryId: municipality.id, indicator: definition, year: 2024 };
    expect(observationForSnapshot(exact, expected)?.value).toBe("0");
    expect(observationForSnapshot(profile([observation(2023)]), expected)).toBeNull();
    expect(observationForSnapshot(profile([observation(2024, { territory_id: otherState.id })]), expected)).toBeNull();
    expect(observationForSnapshot(profile([observation(2024, { indicator_id: "I99" })]), expected)).toBeNull();
    expect(observationForSnapshot(profile([observation(2024, { method_version: "v2" })]), expected)).toBeNull();
    expect(observationForSnapshot(profile([observation(2024, { period: { ...observation(2024).period, start: "2024-03-01" } })]), expected)).toBeNull();
    expect(observationForSnapshot(profile([observation(2024)], { release_id: "rel-old" }), expected)).toBeNull();
  });

  it("CR33-02: pending/error identity resolution never promotes a requested municipality to its parent state", () => {
    const navigation = { state: state.id, municipality: municipality.id, level: "municipality" as const };
    expect(resolveTerritoryIdentity(navigation, "ready", [state], "pending").status).toBe("pending");
    expect(resolveTerritoryIdentity(navigation, "ready", [state], "error").status).toBe("error");
    expect(resolveTerritoryIdentity(navigation, "error").status).toBe("error");
    expect(resolveTerritoryIdentity(navigation, "ready", [state], "ready", [{ ...municipality, parent_id: otherState.id }])).toEqual({ status: "invalid", level: "municipality" });
    expect(resolveTerritoryIdentity(navigation, "ready", [state], "ready", [municipality])).toMatchObject({ status: "valid", territory: { id: municipality.id, level: "municipality" } });
    expect(profileObservationsForTerritory(profile([observation(2024)]), release.id, otherState.id)).toBeNull();
  });

  it("CR33-03: release loading, failure, empty and ready have distinct user-visible states; only the exact scope conflict is special", () => {
    expect(resolveCurrentRelease({ loading: true }).status).toBe("loading");
    expect(resolveCurrentRelease({ loading: false, error: new Error("503") })).toMatchObject({ status: "error" });
    const empty: ReleaseList = { current_release_id: null, data: [], page: { next_cursor: null, limit: 20 } };
    expect(resolveCurrentRelease({ loading: false, data: empty }).status).toBe("empty");
    expect(resolveCurrentRelease({ loading: false, data: { current_release_id: release.id, data: [release], page: empty.page } })).toMatchObject({ status: "ready", release });
    expect(isProfileScopeNotApproved({ status: 409, code: "SCOPE_NOT_APPROVED" })).toBe(true);
    expect(isProfileScopeNotApproved({ status: 409, code: "OTHER_CONFLICT" })).toBe(false);
    const pending = renderToStaticMarkup(createElement(TerritoryProfile, { territory: municipality, release: undefined, releaseState: "loading", definitions: [], definitionsLoading: false, onRetryDefinitions() {}, observations: [], sources: [], sourcesLoading: false, profileLoading: false, historicalEnabled: true, annualPeriodAvailable: true, onCountry() {} }));
    expect(pending).toContain("Verificando release aprovado");
    const failed = renderToStaticMarkup(createElement(TerritoryProfile, { territory: municipality, release: undefined, releaseState: "error", releaseError: new Error("503 indisponível"), onRetryRelease() {}, definitions: [], definitionsLoading: false, onRetryDefinitions() {}, observations: [], sources: [], sourcesLoading: false, profileLoading: false, historicalEnabled: true, annualPeriodAvailable: true, onCountry() {} }));
    expect(failed).toContain("503 indisponível");
    expect(failed).toContain("Tentar novamente");
    const noRelease = renderToStaticMarkup(createElement(TerritoryProfile, { territory: municipality, release: undefined, releaseState: "empty", definitions: [], definitionsLoading: false, onRetryDefinitions() {}, observations: [], sources: [], sourcesLoading: false, profileLoading: false, historicalEnabled: true, annualPeriodAvailable: true, onCountry() {} }));
    expect(noRelease).toContain("Não há release aprovado");
  });

  it("CR33-04: table preserves every non-observed reason and zero even when there are no chart values", () => {
    const rows = [observation(2022, { value: null, status: "suppressed", reason_code: "SMALL_N" }), observation(2023, { value: null, status: "missing", reason_code: "NO_SOURCE" })];
    const html = renderToStaticMarkup(createElement(HistoricalSeries, { observations: rows, unit: "pessoas", categoryLabel: "Total", from: 2022, to: 2023 }));
    expect(html).toContain("Série sem valores observados");
    expect(html).toContain("SMALL_N");
    expect(html).toContain("NO_SOURCE");
    expect(html).toContain("Suprimido");
    expect(html).toContain("Ausente");
    expect((html.match(/<tr>/g) ?? []).length).toBe(3); // header plus both returned periods
    const mixed = renderToStaticMarkup(createElement(HistoricalSeries, { observations: [observation(2022), rows[1]], unit: "pessoas", categoryLabel: "Total", from: 2022, to: 2023 }));
    expect(mixed).toContain("0 pessoas");
    expect(mixed).toContain("NO_SOURCE");
  });

  it("CR33-05: small profile text uses a token with at least 4.5:1 contrast against white", () => {
    const css = readFileSync("src/app/globals.css", "utf8");
    expect(css).toContain("--profile-text-secondary: #4f6055");
    for (const selector of [".indicator-category", ".series-chart-wrap text", ".source-attribution > p", ".source-attribution li span", ".source-attribution li small"]) {
      const rule = css.split("}").find((part) => part.includes(selector) && part.includes("var(--profile-text-secondary)"));
      expect(rule, `CSS selector ${selector}`).toContain("var(--profile-text-secondary)");
    }
    expect(contrastRatio("#4f6055", "#ffffff")).toBeGreaterThanOrEqual(4.5);
  });

  it("CR33-06: release range displays precise exclusive dates without subtracting a calendar year", () => {
    expect(releasePeriodLabel("2024-01-01", "2025-01-01")).toBe("2024-01-01 a 2025-01-01 (fim exclusivo)");
    expect(releasePeriodLabel("2024-03-01", "2024-12-01")).toBe("2024-03-01 a 2024-12-01 (fim exclusivo)");
    expect(releasePeriodLabel("2024-03-01", "2025-03-01")).toBe("2024-03-01 a 2025-03-01 (fim exclusivo)");
    const html = renderToStaticMarkup(createElement(TerritoryHeader, { territory: municipality, release, onCountry() {} }));
    expect(html).toContain("2024-03-01 a 2024-12-01 (fim exclusivo)");
    expect(html).not.toContain("2024–2023");
  });

  it("CR33-07: direct territory links retry the geography root, never query with null version, and resolve after recovery", async () => {
    const navigation = { state: state.id, municipality: municipality.id, level: "municipality" as const };
    const failed = resolveGeographyVersion({ loading: false, error: new Error("503 geographies") });
    expect(failed).toMatchObject({ status: "error" });
    expect(identityRetryTarget(failed)).toBe("geographies");
    expect(resolveTerritoryIdentity(navigation, "error").status).toBe("error");

    let geographiesCalls = 0;
    let territoryCalls = 0;
    let current = failed;
    const retryGeographies = async () => {
      geographiesCalls += 1;
      current = resolveGeographyVersion({ loading: false, data: [geo] });
    };
    const retryTerritories = () => { territoryCalls += 1; };
    if (identityRetryTarget(current) === "geographies") await retryGeographies(); else retryTerritories();
    expect(geographiesCalls).toBe(1);
    expect(territoryCalls).toBe(0);
    expect(current).toMatchObject({ status: "ready", version: { geo_version: "geo-1" } });
    expect(identityRetryTarget(current)).toBe("territories");
    expect(resolveTerritoryIdentity(navigation, "ready", [state], "ready", [municipality])).toMatchObject({ status: "valid", territory: { id: municipality.id } });
    expect(territoryCalls).toBe(0); // no dependent call ran before a non-null version was available
    expect(resolveGeographyVersion({ loading: false, data: [] })).toEqual({ status: "unavailable" });
    expect(resolveTerritoryIdentity(navigation, "unavailable").status).toBe("unavailable");
  });

  it("CR33-08: map year options cover every complete release year while historical bounds stay at ten years", () => {
    const years = completeReleaseYears("2010-01-01", "2025-01-01");
    expect(years).toHaveLength(15);
    expect(years[0]).toBe(2010);
    expect(years.at(-1)).toBe(2024);
    expect(profileSnapshotQueryKey(release.id, municipality.id, years[0])).toEqual(["profile", release.id, municipality.id, 2010]);
    expect(observationYearLabel(observation(2010))).toBe("2010");
    expect(completeReleaseYears("2010-03-01", "2025-03-01")).toEqual(Array.from({ length: 14 }, (_, index) => 2011 + index));
    expect(completeReleaseYears("2010-01-01", "2010-12-01")).toEqual([]);
    expect(completeReleaseYears("2010-01-01", "2011-01-01")).toEqual([2010]);
  });

  it("CR33-09: a municipality outside analytical scope keeps release metadata and sources but no local values or history", () => {
    const source: Source = { id: "src-1", agency: "Ministério da Saúde", dataset: "Catálogo do release", url: "https://example.invalid/source", attribution: "Atribuição", terms_status: "approved", license: "Open", latest_approved_snapshot: null };
    const queryClient = new QueryClient();
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(TerritoryProfile, {
      territory: municipality, release, releaseState: "ready", identityStatus: "valid", definitions: [definition], definitionsLoading: false, onRetryDefinitions() {},
      observations: [observation(2024, { value: "987654" })], sources: [source], sourcesLoading: false,
      profileLoading: false, profileError: new ApiError("fora do escopo", 409, "SCOPE_NOT_APPROVED"), historicalEnabled: true,
      annualPeriodAvailable: true, onCountry() {},
    })));
    expect(html).toContain("Indicador de teste");
    expect(html).toContain("Ministério da Saúde");
    expect(html).toContain("fora do escopo analítico publicado");
    expect(html).toContain("Sem observação");
    expect(html).toContain("Ver série histórica");
    expect(canLoadTerritoryHistory({ expanded: true, territoryAuthorized: false, hasRelease: true })).toBe(false);
    expect(html).not.toContain("987654");

    const mismatch = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(TerritoryProfile, {
      territory: municipality, release, identityStatus: "valid", dataMismatch: true, definitions: [definition], definitionsLoading: false, onRetryDefinitions() {},
      observations: [observation(2024, { value: "987654" })], sources: [source], sourcesLoading: false,
      profileLoading: false, historicalEnabled: true, annualPeriodAvailable: true, onCountry() {},
    })));
    expect(mismatch).toContain("Indicador de teste");
    expect(mismatch).toContain("Ministério da Saúde");
    expect(mismatch).toContain("Resposta territorial inconsistente");
    expect(canLoadTerritoryHistory({ expanded: true, territoryAuthorized: false, hasRelease: true })).toBe(false);
    expect(mismatch).not.toContain("987654");
  });

  it("CR33-03-R: the header never claims no release while checking or failing, and distinguishes cached refresh failure", () => {
    const renderHeader = (props: Partial<Parameters<typeof TerritoryHeader>[0]>) => renderToStaticMarkup(createElement(TerritoryHeader, { territory: municipality, onCountry() {}, ...props }));
    const loading = renderHeader({ releaseState: "loading" });
    expect(loading).toContain("Verificando release aprovado");
    expect(loading).not.toContain("Sem release aprovado");
    const failed = renderHeader({ releaseState: "error" });
    expect(failed).toContain("Falha ao consultar release aprovado");
    expect(failed).not.toContain("Sem release aprovado");
    const empty = renderHeader({ releaseState: "empty" });
    expect(empty).toContain("Sem release aprovado");
    expect(empty).not.toContain("Verificando release aprovado");
    const ready = renderHeader({ releaseState: "ready", release });
    expect(ready).toContain("Release <code>rel-1</code>");
    expect(ready).not.toContain("Sem release aprovado");
    const stale = renderHeader({ releaseState: "ready", release, releaseError: new Error("refresh falhou") });
    expect(stale).toContain("Falha ao atualizar; exibindo release disponível.");
    expect(stale).toContain("rel-1");
    expect(stale).not.toContain("Sem release aprovado");
  });

  it("CR33-09-R: prefilled history cache stays hidden during territorial denial and reappears unchanged after recovery", () => {
    const completeRelease: Release = { ...release, period_start: "2024-01-01", period_end_exclusive: "2025-01-01" };
    const key = historicalObservationQueryKey(completeRelease.id, municipality.id, definition.id, definition.method_version, "all", 2024, 2024);
    const cachedResponse: ObservationList = { release_id: completeRelease.id, data: [observation(2024, { value: "987654" })], page: { next_cursor: null, limit: 10 } };
    const queryClient = new QueryClient();
    queryClient.setQueryData(key, cachedResponse);
    const cached = queryClient.getQueryData<ObservationList>(key);
    expect(cached?.data[0].value).toBe("987654");

    const deniedPanel = renderToStaticMarkup(createElement(HistoricalObservationPanel, {
      expanded: true, territoryAuthorized: false, loading: false, error: new ApiError("fora do escopo", 409, "SCOPE_NOT_APPROVED"),
      observations: cached?.data, unit: "pessoas", categoryLabel: "Total", from: 2024, to: 2024, rangeAvailable: true, onRetry() {},
    }));
    expect(deniedPanel).toContain("Série indisponível para este território");
    expect(deniedPanel).not.toContain("987654");
    expect(deniedPanel).not.toContain("<table");
    expect(deniedPanel).not.toContain("Tentar novamente");

    const recoveredPanel = renderToStaticMarkup(createElement(HistoricalObservationPanel, {
      expanded: true, territoryAuthorized: true, loading: false, observations: cached?.data,
      unit: "pessoas", categoryLabel: "Total", from: 2024, to: 2024, rangeAvailable: true, onRetry() {},
    }));
    expect(recoveredPanel).toContain("987.654 pessoas");
    expect(recoveredPanel).toContain("<table");
    const card = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(IndicatorCard, {
      definition, observations: [], release: completeRelease, territoryId: municipality.id, historicalEnabled: false,
    })));
    expect(card).toContain("Sem observação");
    expect(card).not.toContain("987654");
  });

  it("CR33-07-R: empty geography presents a retry action in profile and map surfaces, disables while fetching, and retries only the root", async () => {
    let geography = resolveGeographyVersion({ loading: false, data: [] });
    const route = { state: state.id, municipality: municipality.id, level: "municipality" as const };
    const retryCalls: string[] = [];
    const profile = renderToStaticMarkup(createElement(TerritoryProfile, {
      territory: municipality, release, identityStatus: "unavailable", identityRetrying: false, onRetryIdentity() { retryCalls.push("geographies"); },
      definitions: [], definitionsLoading: false, onRetryDefinitions() {}, observations: [], sources: [], sourcesLoading: false,
      profileLoading: false, historicalEnabled: true, annualPeriodAvailable: true, onCountry() {},
    }));
    expect(profile).toContain("A seleção da URL foi mantida.");
    expect(profile).toContain("Tentar novamente");
    const profileFetching = renderToStaticMarkup(createElement(TerritoryProfile, {
      territory: municipality, release, identityStatus: "unavailable", identityRetrying: true, onRetryIdentity() {},
      definitions: [], definitionsLoading: false, onRetryDefinitions() {}, observations: [], sources: [], sourcesLoading: false,
      profileLoading: false, historicalEnabled: true, annualPeriodAvailable: true, onCountry() {},
    }));
    expect(profileFetching).toContain("disabled");
    expect(profileFetching).toContain("Atualizando versão geográfica");

    const mapAction = renderToStaticMarkup(createElement(GeographyRetryButton, { isFetching: true, onRetry() { retryCalls.push("map"); } }));
    expect(mapAction).toContain("disabled");
    expect(mapAction).toContain("Atualizando versão geográfica");
    const enabledAction = renderToStaticMarkup(createElement(GeographyRetryButton, { isFetching: false, onRetry() { retryCalls.push("map"); } }));
    expect(enabledAction).not.toContain("disabled");

    const retryRoot = async () => {
      retryCalls.push("geographies");
      geography = resolveGeographyVersion({ loading: false, data: [geo] });
    };
    const retryDependentTerritories = async () => { expect(geography.status).toBe("ready"); retryCalls.push("territories:geo-1"); };
    const firstTarget = await retryTerritoryIdentityQueries(geography, retryRoot, retryDependentTerritories);
    expect(firstTarget).toBe("geographies");
    expect(geography).toMatchObject({ status: "ready", version: { geo_version: "geo-1" } });
    expect(retryCalls).toEqual(["geographies"]);
    const secondTarget = await retryTerritoryIdentityQueries(geography, retryRoot, retryDependentTerritories);
    expect(secondTarget).toBe("territories");
    expect(retryCalls).toEqual(["geographies", "territories:geo-1"]);
    expect(route).toEqual({ state: "52", municipality: "5208707", level: "municipality" });
    expect(resolveTerritoryIdentity(route, "ready", [state], "ready", [municipality]).status).toBe("valid");
  });
});

function contrastRatio(foreground: string, background: string): number {
  const luminance = (hex: string) => {
    const channels = hex.slice(1).match(/.{2}/g)!.map((value) => parseInt(value, 16) / 255).map((value) => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4);
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
  };
  const values = [luminance(foreground), luminance(background)].sort((a, b) => b - a);
  return (values[0] + 0.05) / (values[1] + 0.05);
}
