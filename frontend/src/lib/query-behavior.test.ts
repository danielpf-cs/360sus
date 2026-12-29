import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

describe("geography query identity and cache", () => {
  it("keeps out-of-order state responses in their own cache keys", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const response31 = client.fetchQuery({ queryKey: ["geography-features", "v1", "municipality", "31"], queryFn: () => new Promise<string>((resolve) => setTimeout(() => resolve("minas"), 35)) });
    const response52 = client.fetchQuery({ queryKey: ["geography-features", "v1", "municipality", "52"], queryFn: () => Promise.resolve("goias") });
    expect(await response52).toBe("goias");
    expect(await response31).toBe("minas");
    expect(client.getQueryData(["geography-features", "v1", "municipality", "52"])).toBe("goias");
    expect(client.getQueryData(["geography-features", "v1", "municipality", "31"])).toBe("minas");
    client.clear();
  });

  it("reuses immutable geography cache entries", async () => {
    const client = new QueryClient();
    let calls = 0;
    const options = { queryKey: ["geography-features", "v1", "state"], queryFn: async () => `response-${++calls}`, staleTime: Infinity };
    expect(await client.fetchQuery(options)).toBe("response-1");
    expect(await client.fetchQuery(options)).toBe("response-1");
    expect(calls).toBe(1);
    expect(await client.fetchQuery({ ...options, queryKey: ["geography-features", "v2", "state"] })).toBe("response-2");
    expect(calls).toBe(2);
    client.clear();
  });

  it("aborts a query when a fast selection makes it obsolete", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let wasAborted = false;
    const pending = client.fetchQuery({ queryKey: ["geography-features", "v1", "municipality", "31"], queryFn: ({ signal }) => new Promise<string>((_resolve, reject) => {
      signal.addEventListener("abort", () => { wasAborted = true; reject(signal.reason); }, { once: true });
    }) });
    await Promise.resolve();
    await client.cancelQueries({ queryKey: ["geography-features", "v1", "municipality", "31"] });
    await expect(pending).rejects.toBeDefined();
    expect(wasAborted).toBe(true);
    client.clear();
  });
});
