import { describe, expect, it } from "vitest";
import type { Observation } from "@/lib/api";
import { formatIndicatorValue, historicalObservationQueryKey, observedSegments, profileSnapshotQueryKey } from "@/lib/profile-data";

function observation(year: number, value: string | null, status: Observation["status"] = "observed"): Observation {
  return { id: `${year}`, territory_id: "5208707", indicator_id: "I02", method_version: "test", period: { kind: "year", start: `${year}-01-01`, end_exclusive: `${year + 1}-01-01`, temporal_basis: "annual" }, territorial_role: "resident", category_code: "all", unit: "pessoas", value, numerator: null, denominator: null, status, reason_code: status === "observed" ? null : "NO_VALUE", reference_date: null, coverage: null, evidence: status === "observed" ? [{ source_id: "SRC", source_partition: "p", snapshot_id: "s", artifact_sha256: "a", row_locator: "r", retrieved_at: `${year}-01-01T00:00:00Z` }] : [], limitations: [] };
}

describe("territorial profile presentation model", () => {
  it("preserves numeric zero and distinguishes unavailable null values", () => {
    expect(formatIndicatorValue("0", "observed", null)).toBe("0");
    expect(formatIndicatorValue("0.125", "observed", null)).toBe("0,125");
    expect(formatIndicatorValue(null, "missing", "NO_APPROVED_OBSERVATION")).toBe("NO_APPROVED_OBSERVATION");
    expect(formatIndicatorValue(null, "suppressed", null)).toBe("suppressed");
  });

  it("does not bridge missing years or non-observed statuses in the chart", () => {
    const segments = observedSegments([observation(2020, "0"), observation(2021, null, "missing"), observation(2022, "2"), observation(2024, "4")]);
    expect(segments).toHaveLength(0);
  });

  it("joins only consecutive observed years", () => {
    const segments = observedSegments([observation(2022, "0"), observation(2020, "1"), observation(2021, "2"), observation(2024, "4")]);
    expect(segments.map((item) => [item.from.period.start.slice(0, 4), item.to.period.start.slice(0, 4)])).toEqual([["2020", "2021"], ["2021", "2022"]]);
  });

  it("keeps rapid territory responses isolated by release and territory cache keys", () => {
    const oldRequest = profileSnapshotQueryKey("release-1", "3170206", 2024);
    const nextRequest = profileSnapshotQueryKey("release-1", "5208707", 2024);
    const olderSeries = historicalObservationQueryKey("release-1", "3170206", "I02", "v1", "all", 2015, 2024);
    const newerSeries = historicalObservationQueryKey("release-1", "5208707", "I02", "v1", "all", 2015, 2024);
    expect(oldRequest).not.toEqual(nextRequest);
    expect(olderSeries).not.toEqual(newerSeries);
  });
});
