import { describe, expect, it } from "vitest";
import { approvedIndicators, compatibleMap, filterTerritories, joinMapCells, navigate, navigateToTerritory, returnToNational, simplificationForZoom, territoryShortcutAction } from "@/lib/map-data";
import type { Definition, FeatureCollection, MapResponse, Release } from "@/lib/api";

const release: Release = { id: "rel-1", geo_version: "ibge-mmd-2024-1234567890abcdef", approved_at: "2025-01-01", schema_version: "v1", manifest_sha256: "a".repeat(64), period_start: "2024-01-01", period_end_exclusive: "2025-01-01" };
const map: MapResponse = { release_id: "rel-1", data: { definition: {} as never, coverage: { expected: 2, eligible: 2, valid: 2, missing: 0 }, geometry: { geo_version: release.geo_version, format: "geojson", url: "/v1/geographies/x/features", sha256: "a".repeat(64), join_key: "territory_id", level: "municipality" }, cells: [{ territory_id: "5208707", value: "0.12", status: "observed", reason_code: null, observation_id: "obs-1" }] } };
const features: FeatureCollection = { type: "FeatureCollection", features: [{ type: "Feature", id: "5208707", properties: { territory_id: "5208707" }, geometry: { type: "Point", coordinates: [0, 0] } }, { type: "Feature", id: "3170206", properties: { territory_id: "3170206" }, geometry: { type: "Point", coordinates: [1, 1] } }] };

describe("map contract joins", () => {
  it("accepts map data only for its exact release and geography version", () => {
    expect(compatibleMap(release, map)).toBe(true);
    expect(compatibleMap({ ...release, geo_version: "another-version" }, map)).toBe(false);
    expect(compatibleMap({ ...release, id: "another-release" }, map)).toBe(false);
  });
  it("joins by territory ID and keeps unavailable cells null", () => {
    const joined = joinMapCells(features, map.data.cells);
    expect(joined.features[0].properties.indicator_value).toBe("0.12");
    expect(joined.features[1].properties.indicator_value).toBeNull();
    expect(joined.features[1].properties.indicator_status).toBe("unavailable");
  });
  it("clears municipality on state changes and returns through breadcrumbs", () => {
    const initial = returnToNational();
    const minas = navigate(initial, "state", "31");
    const minasMunicipality = navigate(minas, "municipality", "3170206");
    const fastSwitchToGoias = navigate(minasMunicipality, "state", "52");
    expect(fastSwitchToGoias).toEqual({ state: "52", municipality: null, level: "municipality" });
    const goiasMunicipality = navigate(fastSwitchToGoias, "municipality", "5208707");
    expect(goiasMunicipality).toEqual({ state: "52", municipality: "5208707", level: "municipality" });
    expect(returnToNational()).toEqual({ state: null, municipality: null, level: "state" });
  });
  it("supports the full territorial route with keyboard shortcuts and no mouse", () => {
    const body = { tagName: "BODY" };
    let navigation = returnToNational();
    expect(territoryShortcutAction("+", body)).toBe("enter");
    navigation = navigate(navigation, "state", "31");
    expect(navigation).toEqual({ state: "31", municipality: null, level: "municipality" });
    navigation = navigate(navigation, "municipality", "3170206");
    expect(territoryShortcutAction("-", body)).toBe("back");
    navigation = { state: navigation.state, municipality: null, level: "municipality" };
    navigation = navigate(navigation, "municipality", "3106200");
    expect(navigation.municipality).toBe("3106200");
    expect(territoryShortcutAction("Home", body)).toBe("national");
    navigation = returnToNational();
    expect(navigation).toEqual({ state: null, municipality: null, level: "state" });
  });
  it("leaves keyboard shortcuts to focused form and interactive controls", () => {
    expect(territoryShortcutAction("+", { tagName: "INPUT" })).toBeNull();
    expect(territoryShortcutAction("-", { tagName: "SELECT" })).toBeNull();
    expect(territoryShortcutAction("Home", { isContentEditable: true })).toBeNull();
  });
  it("direct national municipality search switches to its parent state", () => {
    const selected = navigateToTerritory(
      { state: "31", municipality: null, level: "municipality" },
      { id: "5208707", name: "Goiânia", level: "municipality", parent_id: "52", source_sha256: "a", feature_sha256: "b" },
    );
    expect(selected).toEqual({ state: "52", municipality: "5208707", level: "municipality" });
  });
  it("filters visible territories by name or ID and excludes unapproved indicators", () => {
    const territories = [{ id: "31", name: "Minas Gerais", level: "state" as const, parent_id: "BR", source_sha256: "a", feature_sha256: "b" }, { id: "52", name: "Goiás", level: "state" as const, parent_id: "BR", source_sha256: "c", feature_sha256: "d" }];
    expect(filterTerritories(territories, "  goiás ").map((item) => item.id)).toEqual(["52"]);
    expect(filterTerritories(territories, "31").map((item) => item.name)).toEqual(["Minas Gerais"]);
    const definition = (id: string, approval_status: Definition["approval_status"]): Definition => ({ id, approval_status, method_version: "test", title: id, description: "test", unit: "test", formula: "test", period_kind: "year", temporal_basis: "annual", territorial_role: "neutral", aggregation_rule: "sum", categories: [], limitations: [] });
    expect(approvedIndicators([definition("I07", "approved"), definition("I09", "not_approved")]).map((item) => item.id)).toEqual(["I07"]);
    expect(approvedIndicators([])).toEqual([]);
  });
  it("selects a versioned geometry LOD from the current map zoom", () => {
    expect(simplificationForZoom(4.9)).toBe("low");
    expect(simplificationForZoom(6)).toBe("medium");
    expect(simplificationForZoom(8.1)).toBe("high");
  });
});
