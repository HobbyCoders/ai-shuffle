/**
 * Security probes for the egress guard, navigation scheme gate, snapshot
 * secret masking and upload input validation. Browser-free: the guard is
 * driven through its URL decision and CDP pause handler with an injected
 * resolver and a fake CDP session.
 */

import { describe, it, expect } from "vitest";
import { SsrfGuard, type FetchSession, type HostResolver } from "../src/browser.js";
import { classifyIp, compilePolicy, isMetadataHostname, type SsrfPolicy } from "../src/ssrf.js";
import { refusedScheme } from "../src/tools/navigate.js";
import { maskSecretValues, MASKED_VALUE, parseAriaYaml } from "../src/snapshot.js";

const DEFAULT = compilePolicy({} as NodeJS.ProcessEnv);
const LOCAL = compilePolicy({ BROWSER_SSRF_ALLOW: "127.0.0.0/8,::1/128" } as NodeJS.ProcessEnv);

/** A resolver that must not be consulted (IP literals classify without DNS). */
const noDns: HostResolver = async (host) => {
  throw new Error(`unexpected DNS lookup for ${host}`);
};

const table = (map: Record<string, string[]>): HostResolver => async (host) => {
  const addrs = map[host];
  if (!addrs) throw new Error("ENOTFOUND");
  return addrs;
};

describe("SSRF guard — literal address forms reach the classifier canonicalized", () => {
  const guard = new SsrfGuard(DEFAULT, noDns);

  it.each([
    "http://[::1]/",
    "http://[0:0:0:0:0:0:0:1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[::ffff:7f00:1]/",
    "http://[::]:8080/",
    "http://2130706433/",
    "http://0x7f000001/",
    "http://017700000001/",
    "http://127.1/",
    "http://0.0.0.0/",
    "http://0/",
  ])("blocks loopback / unspecified form %s by default", async (url) => {
    expect((await guard.decide(url)).blocked).toBe(true);
  });

  it.each([
    "http://169.254.169.254/latest/meta-data/",
    "http://2852039166/",
    "http://0xa9fea9fe/",
    "http://[::ffff:169.254.169.254]/",
    "http://[::ffff:a9fe:a9fe]/",
    "http://[64:ff9b::a9fe:a9fe]/",
    "http://[64:ff9b::169.254.169.254]/",
    "http://169.254.0.1/",
    "http://[fd00:ec2::254]/",
  ])("blocks metadata / link-local form %s", async (url) => {
    const v = await guard.decide(url);
    expect(v.blocked).toBe(true);
    expect(v.reason).toMatch(/metadata|link-local/i);
  });
});

describe("SSRF guard — metadata is never overridable", () => {
  const permissive = compilePolicy({
    BROWSER_SSRF_ALLOW: "fc00::/7,100.64.0.0/10,169.254.0.0/16,168.63.129.16/32,64:ff9b::/96",
  } as NodeJS.ProcessEnv);

  it.each(["fd00:ec2::254", "fd20:ce::254", "100.100.100.200", "168.63.129.16", "169.254.169.254", "64:ff9b::a9fe:a9fe"])(
    "keeps %s closed even when its surrounding range is allow-listed",
    (ip) => {
      const v = classifyIp(ip, permissive);
      expect(v.blocked).toBe(true);
      expect(v.reason).toMatch(/NOT overridable/);
    },
  );

  it("still opens the rest of an allow-listed unique-local / CGNAT range", () => {
    expect(classifyIp("fd00:ec2::1", permissive).blocked).toBe(false);
    expect(classifyIp("100.100.100.100", permissive).blocked).toBe(false);
  });

  it("refuses metadata host names without trusting DNS", async () => {
    // Even if our resolver says "public", the name itself is refused: Chromium
    // resolves separately and would reach the metadata service on GCP.
    const guard = new SsrfGuard(permissive, table({ "metadata.google.internal": ["8.8.8.8"] }));
    for (const url of [
      "http://metadata.google.internal/computeMetadata/v1/",
      "http://METADATA.google.internal./",
      "http://metadata.goog/",
      "http://instance-data.ec2.internal/",
    ]) {
      const v = await guard.decide(url);
      expect(v.blocked, url).toBe(true);
      expect(v.reason, url).toMatch(/metadata/);
    }
    expect(isMetadataHostname("metadata.google.internal.")).toBe(true);
    expect(isMetadataHostname("example.com")).toBe(false);
  });
});

describe("SSRF guard — hostnames are judged by every resolved address", () => {
  it("blocks a name that resolves to a private or metadata address", async () => {
    const guard = new SsrfGuard(
      DEFAULT,
      table({
        "rebind.example": ["93.184.216.34", "10.0.0.7"],
        "meta.example": ["169.254.169.254"],
        "v6loop.example": ["::1"],
        "public.example": ["93.184.216.34", "2606:2800:220:1::1"],
      }),
    );
    expect((await guard.decide("https://rebind.example/")).reason).toMatch(/10\.0\.0\.7/);
    expect((await guard.decide("https://meta.example/")).reason).toMatch(/metadata/);
    expect((await guard.decide("https://v6loop.example/")).blocked).toBe(true);
    expect((await guard.decide("https://public.example/")).blocked).toBe(false);
  });

  it("treats localhost names (including a trailing root dot) as loopback", async () => {
    const guard = new SsrfGuard(DEFAULT, noDns);
    for (const url of ["http://localhost/", "http://LOCALHOST./", "http://app.localhost:3000/"]) {
      expect((await guard.decide(url)).blocked, url).toBe(true);
    }
    const local = new SsrfGuard(LOCAL, noDns);
    expect((await local.decide("http://localhost.:5173/")).blocked).toBe(false);
  });
});

describe("SSRF guard — operator lists and denied ports", () => {
  it("BROWSER_SSRF_BLOCK wins over BROWSER_SSRF_ALLOW, and over public space", async () => {
    const p = compilePolicy({
      BROWSER_SSRF_ALLOW: "127.0.0.0/8,93.184.216.0/24",
      BROWSER_SSRF_BLOCK: "127.0.0.2/32,93.184.216.34/32",
    } as NodeJS.ProcessEnv);
    const guard = new SsrfGuard(p, noDns);
    expect((await guard.decide("http://127.0.0.1/")).blocked).toBe(false);
    expect((await guard.decide("http://127.0.0.2/")).reason).toMatch(/BROWSER_SSRF_BLOCK/);
    expect((await guard.decide("http://93.184.216.34/")).reason).toMatch(/BROWSER_SSRF_BLOCK/);
  });

  it("always denies the DevTools port on loopback, default and configured", async () => {
    const guard = new SsrfGuard(LOCAL, noDns);
    const v = await guard.decide("http://127.0.0.1:9221/json/list");
    expect(v.blocked).toBe(true);
    expect(v.reason).toMatch(/DevTools/);
    expect((await guard.decide("http://127.0.0.1:5173/")).blocked).toBe(false);

    const custom = compilePolicy({ BROWSER_SSRF_ALLOW: "127.0.0.0/8", CHROME_CDP_PORT: "9555" } as NodeJS.ProcessEnv);
    expect(classifyIp("127.0.0.1", custom, 9555).blocked).toBe(true);
    expect(classifyIp("127.0.0.1", custom, 9221).blocked).toBe(false);
  });

  it("keeps worker ports closed on an allow-listed PUBLIC stand-in for loopback", () => {
    // The app allow-lists this host's own routable address (BROWSER_LOOPBACK_HOST),
    // which on a VPS is public: the worker port there is still the worker.
    const p = compilePolicy({
      BROWSER_SSRF_ALLOW: "127.0.0.0/8,::1/128,203.0.113.9/32",
      BROWSER_SSRF_DENY_PORTS: "8000",
    } as NodeJS.ProcessEnv);
    expect(classifyIp("203.0.113.9", p, 8000).blocked).toBe(true);
    expect(classifyIp("203.0.113.9", p, 5173).blocked).toBe(false);
    // An unrelated public host on the same port is not the worker.
    expect(classifyIp("203.0.113.10", p, 8000).blocked).toBe(false);
  });
});

describe("SSRF guard — schemes and failure handling", () => {
  const guard = new SsrfGuard(DEFAULT, noDns);

  it("guards ws/wss URLs by the same rules", async () => {
    expect((await guard.decide("ws://127.0.0.1:8000/ws")).blocked).toBe(true);
    expect((await guard.decide("wss://169.254.169.254/")).blocked).toBe(true);
  });

  it("fails CLOSED when classification throws", async () => {
    const broken = { ...DEFAULT } as SsrfPolicy;
    Object.defineProperty(broken, "block", { get: () => { throw new Error("boom"); } });
    const v = await new SsrfGuard(broken, noDns).decide("http://8.8.8.8/");
    expect(v.blocked).toBe(true);
    expect(v.reason).toMatch(/guard error/);
  });

  it("the CDP pause handler answers every request: fail on block, continue otherwise", async () => {
    const calls: Array<[string, Record<string, unknown>]> = [];
    const cdp: FetchSession = {
      send: async (method: string, params: Record<string, unknown>) => {
        calls.push([method, params]);
        return {};
      },
    } as FetchSession;
    await guard.handlePaused(cdp, { requestId: "r1", request: { url: "http://169.254.169.254/" } });
    await guard.handlePaused(cdp, { requestId: "r2", request: { url: "https://93.184.216.34/" } });
    expect(calls).toEqual([
      ["Fetch.failRequest", { requestId: "r1", errorReason: "BlockedByClient" }],
      ["Fetch.continueRequest", { requestId: "r2" }],
    ]);
    // The block is remembered for navigate's friendly error.
    expect(guard.blockReasonFor("169.254.169.254")).toMatch(/metadata/);
  });

  it("a CDP error while answering does not escape the handler", async () => {
    const cdp = { send: async () => { throw new Error("Invalid InterceptionId"); } } as unknown as FetchSession;
    await expect(guard.handlePaused(cdp, { requestId: "gone", request: { url: "https://93.184.216.34/" } })).resolves.toBeUndefined();
  });
});

describe("browser_navigate scheme gate", () => {
  it.each([
    "chrome://version/",
    "chrome://settings/passwords",
    "chrome-untrusted://terminal/",
    "devtools://devtools/bundled/inspector.html",
    "chrome-extension://abc/page.html",
    "view-source:file:///etc/passwd",
    "javascript:alert(1)",
    "CHROME://version",
  ])("refuses %s", (url) => {
    expect(refusedScheme(url)).toMatch(/refusing to open/);
  });
});

describe("snapshot password masking", () => {
  const yaml = [
    '- generic [ref=e1] [box=8,8,764,477]:',
    '  - textbox "User" [ref=e3] [box=42,147,185,21]: alice',
    '  - textbox "Pass" [active] [ref=e5] [box=260,147,185,21]: hunter2secret',
    '  - textbox "Tricky" [ref=e6] [box=1,1,1,1]: "p@ss: \\"x\\" #1"',
    '  - text: hunter2secret appears in prose',
    `  - 'textbox "Pass: (required)" [ref=e7]': hunter2secret`,
  ].join("\n");

  it("masks plain and YAML-quoted password values, equal text included", () => {
    const out = maskSecretValues(yaml, ["hunter2secret", 'p@ss: "x" #1']);
    expect(out).not.toMatch(/: hunter2secret$/m);
    expect(out).toContain(`[box=260,147,185,21]: ${MASKED_VALUE}`);
    expect(out).toContain(`[box=1,1,1,1]: ${MASKED_VALUE}`);
    expect(out).not.toContain("p@ss");
    expect(out).toContain("textbox \"User\" [ref=e3] [box=42,147,185,21]: alice");
    expect(out).toContain(`- text: ${MASKED_VALUE} appears in prose`);
  });

  const inRow = (value: string, name: string, before = "") => [
    "- main [ref=e1]:",
    `  - row ${name} [ref=e2]:`,
    '    - textbox "Pass" [ref=e3]:',
    "      - /placeholder: Your password",
    `      - text: ${value}`,
    ...(before ? [before] : []),
  ].join("\n");

  it("masks a value on the text line under its field and in the names around it", () => {
    for (const [secret, value, name, masked] of [
      ["hunter2secret", "hunter2secret", '"Pass hunter2secret"', `"Pass ${MASKED_VALUE}"`],
      ["  wide \t gap\u200b ", "wide gap", '"Pass wide gap"', `"Pass ${MASKED_VALUE}"`],
      ['a "b" \\x41 #1', '"a \\"b\\" \\\\x41 #1"', '"Pass a \\"b\\" \\\\x41 #1"', `"Pass ${MASKED_VALUE}"`],
      ["\u0001$&", '"\\x01$&"', '"Pass \\u0001$&"', `"Pass ${MASKED_VALUE}"`],
      ["/a.b/", "/a.b/", "/a.b/", `"${MASKED_VALUE}"`],
      ["my pass", "my pass", '"Pass my pass"', `"Pass ${MASKED_VALUE}"`], // the longest password wins
    ]) expect(maskSecretValues(inRow(value, name), ["my", secret])).toBe(inRow(MASKED_VALUE, masked));
    // CSS text on the field follows its value, with or without a space.
    for (const after of [" *", "*"]) for (const secret of ["my pass", "/", "7"]) {
      expect(maskSecretValues(inRow(secret + after, '"Pass"'), [secret])).toBe(inRow(MASKED_VALUE + after, '"Pass"'));
    }
    expect(maskSecretValues("- row / [ref=e1]:\n  - cell / [ref=e2]", ["/"])).toBe(`- row "${MASKED_VALUE}" [ref=e1]:\n  - cell "${MASKED_VALUE}" [ref=e2]`);
    // A field can sit inside a composite widget with a field role of its own.
    expect(maskSecretValues('- combobox "Pass" [ref=e2]:\n  - textbox [ref=e3]: hunter2secret', ["hunter2secret"]))
      .toBe(`- combobox "Pass" [ref=e2]:\n  - textbox [ref=e3]: ${MASKED_VALUE}`);
    // Playwright quotes the whole key when a name holds YAML syntax, doubling its quotes.
    const quoted = (value: string) => `- 'row "Pass: ${value}" [ref=e2]':\n  - 'textbox "Pass: x" [ref=e3]': ${value.replace("''", "'")}`;
    expect(maskSecretValues(quoted("it''s"), ["it's"])).toBe(quoted(MASKED_VALUE));
  });

  it("masks a short password as a whole token, not inside words", () => {
    const listing = (one: string) => [
      `- row "${one} item, no 12 or a1b" [ref=e1] [box=1,1,1,1]:`, `  - cell "${one}" [ref=e11]`, '  - textbox "Count" [ref=e6]:', "    - text: 21",
      `- text: ${one}`, `- option "${one}" [selected]`, "- heading [level=1] [ref=e7]: v10",
    ].join("\n");
    expect(maskSecretValues(listing("1"), ["1"])).toBe(listing(MASKED_VALUE));
    expect(maskSecretValues(listing("1"), ["", "  "])).toBe(listing("1"));
  });

  it("keeps roles, refs, attributes and indentation when a password equals one of them", () => {
    const listing = (word: (value: string) => string) => [
      `- 'button "Go: ${word("button")} ${word("e12")}" [active] [ref=e12] [box=1,20,300,40]':`, `  - text: ${word("text")}`,
      `  - heading ${word("/level=1/").replace(/^•+$/, '"$&"')} [level=1] [ref=e13]:`, `    - /url: https://example.com/${word("ref=e13")}`, `- checkbox [checked] [ref=e14]: ${word("[ref=e14]")}`,
    ].join("\n");
    expect(maskSecretValues(listing(value => value), ["button", "e12", "text", "/level=1/", "level", "ref=e13", "[ref=e14]", "checkbox", "1,20", "    ", "- "]))
      .toBe(listing(() => MASKED_VALUE));
  });

  it("masks the names around several fields when one password begins with another", () => {
    const row = (name: string, values: string[]) => [`- row "${name}" [ref=e1]:`, ...values.map((v, i) => `  - textbox [ref=e${i + 2}]: ${v}`)].join("\n");
    expect(maskSecretValues(row("Old blue New blue whale", ["blue", "blue whale"]), ["blue", "blue whale"]))
      .toBe(row(`Old ${MASKED_VALUE} New ${MASKED_VALUE}`, [MASKED_VALUE, MASKED_VALUE]));
  });

  it("masks a value on a malformed line instead of failing", () => {
    for (const value of ['"hunter2secret', '"hunter2secret\\"', '"hunter2secret \\xZZ"', '"hunter2secret \\q"', '"\\', '"', '"hunter2secret" trailing', '"a\u0001hunter2secret"', "a\u2028hunter2secret"]) {
      for (const line of [`- textbox "Pass" [ref=e3]: ${value}`, `- textbox "Pass [ref=e3]: ${value}`, `- 'textbox "Pass: ${value}`]) {
        for (const readable of [undefined, new Set<string>()]) expect(maskSecretValues(line, ["hunter2secret"], readable)).not.toContain("hunter2");
      }
    }
    for (const line of ["", "-", "- textbox", "- textbox:", "- 'textbox \"", "- row \"", "- text:", "\t- textbox: x"]) expect(maskSecretValues(line, ["hunter2secret"])).toBe(line);
  });

  it("prints only the structure of a document whose passwords are not known", () => {
    const framed = (ref: string, inner: string, name: string) => `- iframe [ref=${ref}]:\n  - row "${name}" [ref=f1e2]:\n    - group [ref=f1e3]: ${inner}\n    - text: ${inner}`;
    const page = (outer: string, name: string, first: string, second: string) => [inRow(outer, `"${name}"`), first, second, `- button "${name}" [ref=e9]`].join("\n");
    const plain = page("outer", "Pass", framed("e7", "inner", "Pass"), framed("e8", "inner", "Pass"));
    const hidden = framed("e7", MASKED_VALUE, MASKED_VALUE);
    expect(maskSecretValues(plain, [], new Set(["", "e8"]))).toBe(page("outer", "Pass", hidden, framed("e8", "inner", "Pass")));
    const outside = (second: string) => page(MASKED_VALUE, MASKED_VALUE, hidden, second).replace('"Pass"', `"${MASKED_VALUE}"`);
    // A readable frame stays readable inside a document that is not, and the lines after it are hidden again.
    expect(maskSecretValues(plain, [], new Set(["e8"]))).toBe(outside(framed("e8", "inner", "Pass")));
    expect(maskSecretValues(plain, [], new Set())).toBe(outside(framed("e8", MASKED_VALUE, MASKED_VALUE)));
    // Frames inside frames, a frame whose line is quoted, and one without a ref.
    const nested = (a: string, b: string) => `- iframe [ref=e1]:\n  - text: ${a}\n  - 'iframe "Sign in: form" [ref=f1e1]':\n    - text: ${b}\n  - text: ${a}\n- iframe:\n  - text: ${MASKED_VALUE}`;
    const source = nested("one", "two").replace(MASKED_VALUE, "three");
    expect(maskSecretValues(source, [], new Set(["", "e1"]))).toBe(nested("one", MASKED_VALUE));
    expect(maskSecretValues(source, [], new Set(["", "f1e1"]))).toBe(nested(MASKED_VALUE, "two").replace("Sign in: form", MASKED_VALUE));
  });

  it("keeps separators, quotes and escapes when a password holds them", () => {
    const listing = [
      '- main [ref=e1]:', '  - \'row "Pay: now" [level=2] [ref=e2]\':', '    - textbox "Pass" [ref=e3]: ": Go"', "    - text: Go home", '    - text: "a: \\"b\\" \\\\ \\x07 #1"',
      "    - 'link /a: b/ [ref=e4]':", "      - /url: https://example.com/a", '  - button "It\'s \\"x\\"" [ref=e5]', "  - 'button \"It''s: x\" [ref=e6]'",
    ].join("\n");
    const shape = (text: string) => {
      const walk = (nodes: ReturnType<typeof parseAriaYaml>): unknown[] => nodes.map((n) => [n.role, n.ref, n.attrs, n.hasColon, walk(n.children)]);
      return walk(parseAriaYaml(text));
    };
    for (const secret of [":", ": Go", '"', "'", "\\", "\\x", "x07", "[", "]", "[ref=e4]", "-", "- ", "/", "#", ": \"", "''s:", "\u0007", "ref", "•"]) {
      const out = maskSecretValues(listing, [secret]);
      expect(shape(out), secret).toEqual(shape(listing));
      // Every scalar is still well formed: a quoted one decodes, whatever was masked inside it.
      for (const [quoted] of out.matchAll(/"(?:[^"\\]|\\.)*"/g)) expect(() => JSON.parse(quoted.replace(/\\x/g, "\\u00")), secret).not.toThrow();
    }
    expect(maskSecretValues(listing, [": Go"]).split("\n").slice(2, 4)).toEqual([`    - textbox "Pass" [ref=e3]: ${MASKED_VALUE}`, "    - text: Go home"]);
  });

  it("masks very long, repeated and overlapping passwords in one pass", () => {
    const long = "Long-fixture ".repeat(6000).trim();
    const started = performance.now();
    expect(maskSecretValues(inRow(long, '"Pass blue7fish"'), [long, "blue7fish"])).toBe(inRow(MASKED_VALUE, `"Pass ${MASKED_VALUE}"`));
    expect(maskSecretValues(inRow("a".repeat(60000), '"Pass"'), ["a".repeat(30000), "a"])).toBe(inRow(MASKED_VALUE, '"Pass"'));
    expect(performance.now() - started).toBeLessThan(2000);
    expect(maskSecretValues("- text: say abcdef now", ["abcd", "cdef"])).toBe(`- text: say ${MASKED_VALUE} now`);
  });
});
