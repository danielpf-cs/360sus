import { describe, expect, it } from "vitest";
import { explorerRouteUrl, parseExplorerRoute, profileTerritoryId, releaseYearRange } from "@/lib/explorer-route";

describe("shareable territorial routes", () => {
  it("round trips national, state and municipality profile URLs", () => {
    expect(explorerRouteUrl({ navigation: { state: null, municipality: null, level: "state" }, view: "profile" })).toBe("/?view=profile");
    const stateUrl = explorerRouteUrl({ navigation: { state: "31", municipality: null, level: "municipality" }, view: "profile" });
    expect(stateUrl).toBe("/?state=31&view=profile");
    expect(parseExplorerRoute(new URLSearchParams(stateUrl.slice(2)))).toEqual({ navigation: { state: "31", municipality: null, level: "municipality" }, view: "profile" });
    const municipalityUrl = explorerRouteUrl({ navigation: { state: "52", municipality: "5208707", level: "municipality" }, view: "profile" });
    expect(municipalityUrl).toBe("/?state=52&municipality=5208707&view=profile");
    expect(parseExplorerRoute(new URLSearchParams(municipalityUrl.slice(2)))).toEqual({ navigation: { state: "52", municipality: "5208707", level: "municipality" }, view: "profile" });
  });

  it("drops an orphan municipality and defaults safely to the map", () => {
    expect(parseExplorerRoute(new URLSearchParams("municipality=5208707"))).toEqual({ navigation: { state: null, municipality: null, level: "state" }, view: "map" });
  });

  it("identifies national profile and caps history at the API ten-year window", () => {
    expect(profileTerritoryId({ state: null, municipality: null, level: "state" })).toBe("BR");
    expect(profileTerritoryId({ state: "31", municipality: null, level: "municipality" })).toBe("31");
    expect(profileTerritoryId({ state: "31", municipality: "3170206", level: "municipality" })).toBe("3170206");
    expect(releaseYearRange("2010-01-01", "2025-01-01")).toEqual({ from: 2015, to: 2024 });
    expect(releaseYearRange("2024-01-01", "2025-01-01")).toEqual({ from: 2024, to: 2024 });
    expect(releaseYearRange("2024-03-01", "2024-12-01")).toBeNull();
  });
});
