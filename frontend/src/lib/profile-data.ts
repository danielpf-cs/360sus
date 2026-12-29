import type { Observation } from "@/lib/api";

export function profileSnapshotQueryKey(releaseId: string, territoryId: string, year: number) {
  return ["profile", releaseId, territoryId, year] as const;
}

export function historicalObservationQueryKey(releaseId: string, territoryId: string, indicatorId: string, methodVersion: string, categoryCode: string, yearFrom: number, yearTo: number) {
  return ["territory-observations", releaseId, territoryId, indicatorId, methodVersion, categoryCode, yearFrom, yearTo] as const;
}

export function formatIndicatorValue(value: string | null, status: Observation["status"], reasonCode: string | null): string {
  if (status !== "observed" || value === null) return reasonCode ?? status;
  const decimals = value.split(".")[1]?.length ?? 0;
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value;
  return new Intl.NumberFormat("pt-BR", { maximumFractionDigits: Math.min(decimals, 12), minimumFractionDigits: Math.min(decimals, 12) }).format(numeric);
}

export function observedSegments(observations: Observation[]) {
  const observed = observations
    .filter((item) => item.status === "observed" && item.value !== null)
    .sort((a, b) => a.period.start.localeCompare(b.period.start));
  return observed.slice(1).flatMap((item, index) => {
    const previous = observed[index];
    return Number(item.period.start.slice(0, 4)) - Number(previous.period.start.slice(0, 4)) === 1
      ? [{ from: previous, to: item }]
      : [];
  });
}

