import { describe, it, expect } from "vitest";
import {
  parseIp,
  parseCidr,
  parseCidrList,
  ipInCidr,
  normalizeIp,
  classifyIp,
  compilePolicy,
} from "../src/ssrf.js";

/** Default policy (no env overrides). */
const DEFAULT = compilePolicy({} as NodeJS.ProcessEnv);

describe("parseCidr / parseCidrList", () => {
  it("tolerates whitespace, commas, empties, and drops junk", () => {
    const list = parseCidrList(" 10.0.0.0/8 ,, 192.168.0.0/16 ,garbage, ::1 ");
    expect(list.map((c) => c.text)).toEqual(["10.0.0.0/8", "192.168.0.0/16", "::1"]);
    expect(parseCidrList(undefined)).toEqual([]);
    expect(parseCidrList("")).toEqual([]);
  });
});

describe("ipInCidr", () => {
  it("matches within and rejects outside the range", () => {
    const c = parseCidr("172.16.0.0/12")!;
    expect(ipInCidr(parseIp("172.16.5.5")!, c)).toBe(true);
    expect(ipInCidr(parseIp("172.31.255.255")!, c)).toBe(true);
    expect(ipInCidr(parseIp("172.32.0.1")!, c)).toBe(false);
    expect(ipInCidr(parseIp("10.0.0.1")!, c)).toBe(false);
  });
});

describe("classifyIp — default policy", () => {
  it("BLOCKS cloud metadata (credential-theft vector)", () => {
    expect(classifyIp("169.254.169.254", DEFAULT).blocked).toBe(true);
    expect(classifyIp("169.254.0.1", DEFAULT).blocked).toBe(true);
    expect(classifyIp("169.254.169.254", DEFAULT).reason).toMatch(/metadata/i);
  });

  it("BLOCKS loopback, including ::ffff:127.0.0.1 and ::1", () => {
    expect(classifyIp("127.0.0.1", DEFAULT).blocked).toBe(true);
    expect(classifyIp("127.1.2.3", DEFAULT).blocked).toBe(true);
    expect(classifyIp("::1", DEFAULT).blocked).toBe(true);
    // IPv4-mapped loopback must normalize before classification.
    expect(classifyIp("::ffff:127.0.0.1", DEFAULT).blocked).toBe(true);
  });

  it("classifies IPv4-compatible, IPv4-translated and NAT64 local-use forms by their IPv4 address", () => {
    const denyPort = compilePolicy({ BROWSER_SSRF_DENY_PORTS: "8000" } as NodeJS.ProcessEnv);
    for (const ip of ["::7f00:1", "::127.0.0.1", "::ffff:0:7f00:1", "::ffff:0:127.0.0.1", "64:ff9b:1::7f00:1", "64:ff9b:1::a9fe:a9fe", "::a9fe:a9fe", "::ffff:0:a00:1"]) {
      expect(classifyIp(ip, DEFAULT).blocked, ip).toBe(true);
      expect(classifyIp(ip, denyPort, 8000).blocked, ip).toBe(true);
    }
    expect(classifyIp("::a9fe:a9fe", DEFAULT).reason).toMatch(/metadata/i);
    // Other layouts inside the local-use /48 are default-blocked.
    expect(classifyIp("64:ff9b:1:7f00:0:100::", DEFAULT).blocked).toBe(true);
    // Public IPv4 behind these forms stays public; :: and ::1 keep their IPv6 meaning.
    expect(classifyIp("::ffff:0:5db8:d822", DEFAULT).blocked).toBe(false);
    expect(normalizeIp("::7f00:1")).toBe("127.0.0.1");
    const v6Loopback = compilePolicy({ BROWSER_SSRF_ALLOW: "::1/128" } as NodeJS.ProcessEnv);
    expect(classifyIp("::1", v6Loopback).blocked).toBe(false);
    expect(classifyIp("::", DEFAULT).reason).toMatch(/IPv6 unspecified/);
  });

  it("BLOCKS 0.0.0.0/8 and IPv6 link-local by default", () => {
    expect(classifyIp("0.0.0.0", DEFAULT).blocked).toBe(true);
    expect(classifyIp("fe80::1", DEFAULT).blocked).toBe(true);
  });

  it("BLOCKS RFC1918, carrier-grade NAT and IPv6 unique-local by default", () => {
    for (const ip of ["10.0.0.1", "172.16.9.9", "192.168.1.10", "100.64.0.1", "fc00::1234", "::ffff:10.0.0.1"]) {
      const v = classifyIp(ip, DEFAULT);
      expect(v.blocked, ip).toBe(true);
      expect(v.reason, ip).toContain("BROWSER_SSRF_ALLOW");
    }
    expect(classifyIp("100.64.0.1", DEFAULT).reason).toMatch(/Tailscale/);
  });

  it("an allow-list entry opens exactly that LAN host", () => {
    const p = compilePolicy({ BROWSER_SSRF_ALLOW: "192.168.1.20/32" } as NodeJS.ProcessEnv);
    expect(classifyIp("192.168.1.20", p).blocked).toBe(false);
    expect(classifyIp("192.168.1.21", p).blocked).toBe(true);
  });

  it("ALLOWS public addresses", () => {
    expect(classifyIp("8.8.8.8", DEFAULT).blocked).toBe(false);
    expect(classifyIp("2606:4700:4700::1111", DEFAULT).blocked).toBe(false);
  });

  it("fails closed on an unparseable address", () => {
    expect(classifyIp("not-an-ip", DEFAULT).blocked).toBe(true);
  });
});

describe("classifyIp — env overrides & precedence", () => {
  it("BROWSER_SSRF_BLOCK adds a block that the allow-list cannot lift", () => {
    const p = compilePolicy({
      BROWSER_SSRF_BLOCK: "10.0.0.0/8",
      BROWSER_SSRF_ALLOW: "10.0.0.0/8",
    } as NodeJS.ProcessEnv);
    expect(classifyIp("10.1.2.3", p).blocked).toBe(true);
    expect(classifyIp("10.1.2.3", p).reason).toMatch(/BROWSER_SSRF_BLOCK/);
    // A public IP is still allowed.
    expect(classifyIp("8.8.8.8", p).blocked).toBe(false);
  });

  it("metadata stays BLOCKED even when explicitly listed in BROWSER_SSRF_ALLOW", () => {
    const p = compilePolicy({
      BROWSER_SSRF_ALLOW: "169.254.0.0/16,169.254.169.254",
    } as NodeJS.ProcessEnv);
    expect(classifyIp("169.254.169.254", p).blocked).toBe(true);
    expect(classifyIp("169.254.169.254", p).reason).toMatch(/metadata/i);
  });
});

describe("local-mode loopback default (as injected by app/core/mcp_config.py)", () => {
  // The app injects BROWSER_SSRF_ALLOW="127.0.0.0/8,::1/128" on local/self-hosted
  // installs. These assert the server honours that exact string end to end.
  const LOCAL = compilePolicy({
    BROWSER_SSRF_ALLOW: "127.0.0.0/8,::1/128",
  } as NodeJS.ProcessEnv);

  it("allows the whole loopback range, v4 and v6", () => {
    expect(classifyIp("127.0.0.1", LOCAL).blocked).toBe(false);
    expect(classifyIp("127.99.1.2", LOCAL).blocked).toBe(false);
    expect(classifyIp("::1", LOCAL).blocked).toBe(false);
    // IPv4-mapped loopback resolves through the same rule.
    expect(classifyIp("::ffff:127.0.0.1", LOCAL).blocked).toBe(false);
  });

  it("still blocks metadata, link-local and 0.0.0.0/8", () => {
    expect(classifyIp("169.254.169.254", LOCAL).blocked).toBe(true);
    expect(classifyIp("fe80::1", LOCAL).blocked).toBe(true);
    expect(classifyIp("0.0.0.0", LOCAL).blocked).toBe(true);
  });

  it("an operator's explicit allow-list is used verbatim, not merged with loopback", () => {
    // mcp_config passes an explicit BROWSER_SSRF_ALLOW straight through; the
    // server must not quietly widen it.
    const explicit = compilePolicy({
      BROWSER_SSRF_ALLOW: "127.0.0.1/32",
    } as NodeJS.ProcessEnv);
    expect(classifyIp("127.0.0.1", explicit).blocked).toBe(false);
    expect(classifyIp("127.0.0.2", explicit).blocked).toBe(true);
    expect(classifyIp("::1", explicit).blocked).toBe(true);
  });
});

describe("worker ports (BROWSER_SSRF_DENY_PORTS)", () => {
  const p = compilePolicy({
    BROWSER_SSRF_ALLOW: "127.0.0.0/8,::1/128,172.17.0.5/32",
    BROWSER_SSRF_DENY_PORTS: "8000,8001",
  } as NodeJS.ProcessEnv);

  it("keeps the worker's own ports closed on allowed internal addresses", () => {
    expect(classifyIp("127.0.0.1", p, 8000).blocked).toBe(true);
    expect(classifyIp("::1", p, 8001).blocked).toBe(true);
    expect(classifyIp("172.17.0.5", p, 8000).blocked).toBe(true);
    expect(classifyIp("127.0.0.1", p, 8000).reason).toMatch(/worker/);
  });
});

describe("documented runtime defaults (docs/internal/DEVELOPMENT.md, .env.example)", () => {
  // What app/core/mcp_config.py hands this server with nothing configured by the
  // operator. Every runtime (Docker, native, desktop) gets loopback plus this
  // host's own address (the loopback stand-in); BROWSER_SSRF_ALLOW_LOOPBACK=false
  // injects no BROWSER_SSRF_ALLOW at all.
  const DOCKER = compilePolicy({
    BROWSER_SSRF_ALLOW: "127.0.0.0/8,::1/128,172.17.0.5/32",
    BROWSER_SSRF_DENY_PORTS: "8000,8001",
  } as NodeJS.ProcessEnv);
  const NATIVE = compilePolicy({
    BROWSER_SSRF_ALLOW: "127.0.0.0/8,::1/128,192.168.1.20/32",
    BROWSER_SSRF_DENY_PORTS: "8000,8001",
  } as NodeJS.ProcessEnv);
  const LOOPBACK_OFF = compilePolicy({ BROWSER_SSRF_DENY_PORTS: "8000,8001" } as NodeJS.ProcessEnv);

  it("BROWSER_SSRF_ALLOW_LOOPBACK=false refuses loopback and names the setting", () => {
    for (const ip of ["127.0.0.1", "::1", "::ffff:127.0.0.1", "::", "172.17.0.5"]) {
      expect(classifyIp(ip, LOOPBACK_OFF, 5173).blocked, ip).toBe(true);
    }
    expect(classifyIp("127.0.0.1", LOOPBACK_OFF, 5173).reason).toContain("BROWSER_SSRF_ALLOW_LOOPBACK");
  });
});
