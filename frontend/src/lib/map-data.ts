import type { Definition, FeatureCollection, MapCell, MapResponse, Release, Territory } from "@/lib/api";

export function compatibleMap(release: Release, map: MapResponse): boolean {
  return release.id === map.release_id && release.geo_version === map.data.geometry.geo_version && map.data.geometry.join_key === "territory_id";
}

export function joinMapCells(features: FeatureCollection, cells: MapCell[]): FeatureCollection {
  const byTerritory = new Map(cells.map((cell) => [cell.territory_id, cell]));
  if (byTerritory.size !== cells.length || cells.some((cell) => !features.features.some((feature) => feature.properties.territory_id === cell.territory_id))) {
    throw new Error("Map cells do not match their versioned territory geometry.");
  }
  return {
    ...features,
    features: features.features.map((feature) => {
      const cell = byTerritory.get(feature.properties.territory_id);
      return { ...feature, properties: { ...feature.properties,
        indicator_value: cell?.status === "observed" ? cell.value : null,
        indicator_status: cell?.status ?? "unavailable",
      } };
    }),
  };
}

export type Navigation = { state: string | null; municipality: string | null; level: "state" | "municipality" };
export type TerritoryShortcut = "enter" | "back" | "national";
export function territoryShortcutAction(
  key: string,
  target: { tagName?: string; isContentEditable?: boolean } = {},
): TerritoryShortcut | null {
  const tagName = target.tagName?.toUpperCase();
  if (target.isContentEditable || (tagName && ["INPUT", "TEXTAREA", "SELECT", "BUTTON", "A"].includes(tagName))) return null;
  if (key === "+" || key === "Add") return "enter";
  if (key === "-" || key === "Subtract") return "back";
  if (key === "Home") return "national";
  return null;
}

export function navigate(navigation: Navigation, level: "state" | "municipality", id: string): Navigation {
  return level === "state" ? { state: id, municipality: null, level: "municipality" } : { ...navigation, municipality: id, level: "municipality" };
}

export function returnToNational(): Navigation {
  return { state: null, municipality: null, level: "state" };
}

export function navigateToTerritory(navigation: Navigation, territory: Territory): Navigation {
  if (territory.level === "municipality") {
    return territory.parent_id
      ? { state: territory.parent_id, municipality: territory.id, level: "municipality" }
      : navigation;
  }
  return navigate(navigation, "state", territory.id);
}

export function approvedIndicators(definitions: Definition[]): Definition[] {
  return definitions.filter((definition) => definition.approval_status === "approved");
}

export function filterTerritories(territories: Territory[], query: string): Territory[] {
  const normalized = query.trim().toLocaleLowerCase("pt-BR");
  if (!normalized) return territories;
  return territories.filter((territory) => territory.name.toLocaleLowerCase("pt-BR").includes(normalized) || territory.id.includes(normalized));
}

export function simplificationForZoom(zoom: number): "low" | "medium" | "high" {
  if (zoom < 5) return "low";
  if (zoom <= 8) return "medium";
  return "high";
}
