import { describe, expect, it } from "vitest";
import { decimalsOf, major, toMinor } from "./money";
import { agencyHeaders, DEFAULT_AGENCY_HOSTS, hostAllowed, parseHosts, uploadOrigin } from "./policy";

const hosts = parseHosts(DEFAULT_AGENCY_HOSTS);

describe("agency host only", () => {
  it.each([
    ["partners.quicktestspace.site", true],
    ["PARTNERS.hyperchat.space:443", true],
    ["partners.localhost:3003", true],
    ["admin.quicktestspace.site", false],
    ["dashboard.hyperchat.space", false],
    ["hyperchat.space", false],
    ["", false],
  ])("%s -> %s", (host, ok) => {
    expect(hostAllowed(host, hosts, undefined)).toBe(ok);
  });
});

describe("agency headers", () => {
  it("allows pictures from the page itself and data: addresses only (the agency's logo is one)", () => {
    const csp = agencyHeaders("n", "https://api.quicktestspace.site", {
      dev: false,
      https: true,
      upload: null,
    })["Content-Security-Policy"];
    expect(csp?.split(";").map((rule) => rule.trim())).toContain("img-src 'self' data:");
  });

  it("allows the API, and the invoice store only when configured", () => {
    const csp = (upload: string | null) =>
      agencyHeaders("n", "https://api.quicktestspace.site", { dev: false, https: true, upload })[
        "Content-Security-Policy"
      ];
    expect(csp(null)).toContain("connect-src 'self' https://api.quicktestspace.site;");
    expect(csp("https://acct.r2.cloudflarestorage.com")).toContain(
      "connect-src 'self' https://api.quicktestspace.site https://acct.r2.cloudflarestorage.com;",
    );
    expect(csp(null)).toContain("frame-ancestors 'none'");
  });

  it("accepts only a bare https origin for the invoice store", () => {
    expect(uploadOrigin(undefined)).toBeNull();
    expect(uploadOrigin("https://acct.r2.cloudflarestorage.com")).toBe(
      "https://acct.r2.cloudflarestorage.com",
    );
    expect(() => uploadOrigin("https://acct.r2.cloudflarestorage.com/bucket")).toThrow();
    expect(() => uploadOrigin("http://acct.r2.cloudflarestorage.com")).toThrow();
    expect(() => uploadOrigin("not a url")).toThrow();
  });
});

describe("money", () => {
  it("parses amounts by string arithmetic, in the currency's own decimals", () => {
    expect(decimalsOf("INR")).toBe(2);
    expect(toMinor("12500.5", "INR")).toBe(1250050);
    expect(toMinor("0.1", "INR")).toBe(10);
    expect(toMinor("10.001", "INR")).toBeNull();
    expect(toMinor("1.5", "JPY")).toBeNull();
    expect(toMinor("0", "INR")).toBeNull();
    expect(toMinor("-5", "INR")).toBeNull();
    expect(toMinor("1e3", "INR")).toBeNull();
  });

  it("formats minor units without floats", () => {
    expect(major(1250050, "INR")).toBe("12500.50 INR");
    expect(major(-100, "INR")).toBe("-1.00 INR");
    expect(major(5, "INR")).toBe("0.05 INR");
    expect(major(1500, "JPY")).toBe("1500 JPY");
  });
});
