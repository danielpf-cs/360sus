import type { Navigation } from "@/lib/map-data";

export type ExplorerView = "map" | "profile";
export type ExplorerRoute = { navigation: Navigation; view: ExplorerView };

export function parseExplorerRoute(params: Pick<URLSearchParams, "get">): ExplorerRoute {
  const state = params.get("state")?.trim() || null;
  const municipality = params.get("municipality")?.trim() || null;
  const view = params.get("view") === "profile" ? "profile" : "map";
  return {
    navigation: {
      state,
      municipality: state ? municipality : null,
      level: state ? "municipality" : "state",
    },
    view,
  };
}

export function explorerRouteUrl(route: ExplorerRoute): string {
  const params = new URLSearchParams();
  if (route.navigation.state) params.set("state", route.navigation.state);
  if (route.navigation.municipality) params.set("municipality", route.navigation.municipality);
  if (route.view === "profile") params.set("view", "profile");
  const query = params.toString();
  return query ? `/?${query}` : "/";
}

export function profileTerritoryId(navigation: Navigation): string {
  return navigation.municipality ?? navigation.state ?? "BR";
}

export function releaseYearRange(periodStart: string, periodEndExclusive: string): { from: number; to: number } | null {
  const first = Number(periodStart.slice(0, 4));
  const last = Number(periodEndExclusive.slice(0, 4));
  const complete = Array.from({ length: Math.max(0, last - first + 1) }, (_, offset) => first + offset)
    .filter((year) => periodStart <= `${year}-01-01` && periodEndExclusive >= `${year + 1}-01-01`);
  if (!complete.length) return null;
  const to = complete[complete.length - 1];
  return { from: Math.max(complete[0], to - 9), to };
}

