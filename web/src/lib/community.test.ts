import { afterEach, describe, expect, it, vi } from "vitest";
import { checkCommunity, cleanCommunity, validCommunity } from "./community";
import { API_URL } from "./info";

describe("validCommunity (same rule as app/community.py)", () => {
  it("accepts DNS labels", () => {
    for (const n of ["a", "9", "mi-comunidad", "a--b", "x".repeat(32)]) expect(validCommunity(n)).toBe(true);
  });
  it("rejects anything else", () => {
    for (const n of ["", "-abc", "abc-", "xn--abc", "ab--c", "a.b", "a_b", "MiComunidad", "ñandú", "x".repeat(33)])
      expect(validCommunity(n)).toBe(false);
  });
  it("cleans case and spaces", () => {
    expect(cleanCommunity("  Mi-Comunidad ")).toBe("mi-comunidad");
  });
});

const reply = (status: number, body: unknown) =>
  vi.fn().mockResolvedValue({ ok: status === 200, status, json: () => Promise.resolve(body) });

describe("checkCommunity (asks the LNURL metadata with ?community=)", () => {
  afterEach(() => vi.unstubAllGlobals());
  it("ok when the service answers a payRequest", async () => {
    const f = reply(200, { tag: "payRequest" });
    vi.stubGlobal("fetch", f);
    expect(await checkCommunity("bc1qx", "mi-comunidad")).toBe("ok");
    expect(f.mock.calls[0][0]).toBe(`${API_URL}/.well-known/lnurlp/bc1qx?community=mi-comunidad`);
  });
  it("unknown on 400 Unknown community", async () => {
    vi.stubGlobal("fetch", reply(400, { status: "ERROR", reason: "Unknown community 'x' (…)" }));
    expect(await checkCommunity("bc1qx", "x")).toBe("unknown");
  });
  it("unverified on anything else", async () => {
    vi.stubGlobal("fetch", reply(400, { status: "ERROR", reason: "Unknown host '127.0.0.1:8000'" }));
    expect(await checkCommunity("bc1qx", "x")).toBe("unverified");
    vi.stubGlobal("fetch", reply(503, { status: "ERROR", reason: "Service halted" }));
    expect(await checkCommunity("bc1qx", "x")).toBe("unverified");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    expect(await checkCommunity("bc1qx", "x")).toBe("unverified");
  });
});
