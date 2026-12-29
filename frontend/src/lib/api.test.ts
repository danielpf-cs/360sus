import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, api } from "@/lib/api";

afterEach(() => vi.unstubAllGlobals());

describe("API adapter contract", () => {
  it("requests geography with version, level and parent ID", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ geo_version: "ibge-mmd-2024-1234567890abcdef", data: [] }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await api.territories("ibge-mmd-2024-1234567890abcdef", "municipality", "31");
    expect(fetchMock.mock.calls[0][0]).toBe("/api/backend/v1/geographies/ibge-mmd-2024-1234567890abcdef/territories?level=municipality&parent_id=31");
  });

  it("bounds national municipality search without requesting geometry", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ geo_version: "ibge-mmd-2024-1234567890abcdef", data: [] }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await api.territories("ibge-mmd-2024-1234567890abcdef", "municipality", undefined, undefined, "Goiânia", 10);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/backend/v1/geographies/ibge-mmd-2024-1234567890abcdef/territories?level=municipality&search=Goi%C3%A2nia&limit=10");
  });

  it("passes cancellation to fetch for obsolete selections", async () => {
    const controller = new AbortController();
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ type: "FeatureCollection", features: [] }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await api.features("ibge-mmd-2024-1234567890abcdef", "state", undefined, controller.signal);
    expect(fetchMock.mock.calls[0][1].signal).toBe(controller.signal);
  });

  it("preserves API problem code and status", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ code: "GEOMETRY_UNAVAILABLE", detail: "No matching version." }), { status: 409 })));
    const request = api.geographies();
    await expect(request).rejects.toBeInstanceOf(ApiError);
    await expect(request).rejects.toMatchObject({ status: 409, code: "GEOMETRY_UNAVAILABLE" });
  });

  it("requests observations using catalog method, category and an inclusive ten-year window", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ release_id: "rel", data: [], page: { next_cursor: null, limit: 200 } }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const definition = { id: "I02", method_version: "v3", categories: [], approval_status: "approved" } as never;
    await api.observations("rel", "5208707", definition, "all", 2015, 2024);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/backend/v1/observations?release_id=rel&territory_id=5208707&indicator_id=I02&method_version=v3&category_code=all&year_from=2015&year_to=2024&period_kind=year&limit=200");
  });

  it("loads source attribution from the same approved release", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ release_id: "rel", data: [], page: { next_cursor: null, limit: 200 } }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await api.sources("release with spaces");
    expect(fetchMock.mock.calls[0][0]).toBe("/api/backend/v1/sources?release_id=release%20with%20spaces&limit=200");
  });

  it("passes an abort signal to profile queries for rapidly changing territory selections", async () => {
    const controller = new AbortController();
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ release_id: "rel", data: { territory: {}, observations: [], unapproved_indicator_ids: [] } }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await api.profile("rel", "5208707", 2024, controller.signal);
    expect(fetchMock.mock.calls[0][1].signal).toBe(controller.signal);
  });
});
