import { describe, it, expect } from "vitest";
import { TOOL_CATALOG } from "../src/catalog.js";
import { TOOL_DEFINITIONS } from "../src/tools/index.js";
import { readFileSync } from "node:fs";
import { validateInput, watchSchema } from "../src/schemas.js";
import { parseBatchAction } from "../src/tools/batch.js";

 describe("metadata-only browser catalog", () => {
  it("has exact runtime catalog parity, including order and all schemas", () => {
    expect(TOOL_CATALOG).toEqual(TOOL_DEFINITIONS.map(({ run, ...metadata }) => metadata));
    expect(new Set(TOOL_CATALOG.map(t => t.name)).size).toBe(17);
    for (const definition of TOOL_DEFINITIONS) expect(typeof definition.run).toBe("function");
  });
  it("only allows a single bounded watch of the active player", () => {
    for (const input of [{}, { seconds: 1 }, { seconds: 12 }]) expect(validateInput(watchSchema, input).ok).toBe(true);
    for (const input of [{ seconds: 0 }, { seconds: 13 }, { url: "https://fixture.test" }, { selector: "video" }]) {
      expect(validateInput(watchSchema, input).ok).toBe(false);
    }
    expect(parseBatchAction('{"tool":"browser_watch"}').error).toMatch(/separately/);
  });
  it("exports the same metadata for native sessions at build time", () => {
    const exported = JSON.parse(readFileSync(new URL("../dist/catalog.json", import.meta.url), "utf8"));
    expect(exported.version).toBe(1);
    expect(exported.tools).toEqual(TOOL_CATALOG);
  });
});
