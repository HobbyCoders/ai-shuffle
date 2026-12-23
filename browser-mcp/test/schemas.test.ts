import { describe, it, expect } from "vitest";
import {
  TOOL_SCHEMAS,
  normalizeOptionalInput,
  validateInput,
  navigateSchema,
  actSchema,
  screenshotSchema,
  consoleSchema,
  networkSchema,
  ACT_KINDS,
} from "../src/schemas.js";

const BANNED = ["anyOf", "oneOf", "allOf", "$ref", "not", "if", "then"];

/** Collect every object key that appears anywhere in a value. */
function allKeys(value: unknown, acc: Set<string> = new Set()): Set<string> {
  if (Array.isArray(value)) {
    for (const el of value) allKeys(el, acc);
  } else if (value && typeof value === "object") {
    for (const [k, v] of Object.entries(value)) {
      acc.add(k);
      allKeys(v, acc);
    }
  }
  return acc;
}

describe("schema floor (OpenAI strict / Gemini compat)", () => {
  it("contains no banned JSON-schema constructs (as schema keys) anywhere", () => {
    // Check object KEYS, not raw substrings — English text like "Shift" happens
    // to contain "if" but is not a schema construct.
    const keys = allKeys(TOOL_SCHEMAS);
    for (const construct of BANNED) {
      expect(keys.has(construct)).toBe(false);
    }
  });

  it("is flat: every property is a primitive/enum/array-of-primitive, no nested objects", () => {
    for (const schema of Object.values(TOOL_SCHEMAS)) {
      expect(schema.type).toBe("object");
      expect(schema.additionalProperties).toBe(false);
      for (const prop of Object.values(schema.properties)) {
        expect(["string", "number", "integer", "boolean", "array"]).toContain(prop.type);
        if (prop.type === "array") {
          expect(["string", "number", "integer", "boolean"]).toContain(prop.items?.type);
        }
      }
    }
  });
});

describe("normalizeOptionalInput", () => {
  it("removes strict-schema placeholders from optional fields", () => {
    expect(
      normalizeOptionalInput(actSchema, {
        kind: "hover",
        ref: "e6",
        coordinate: [],
        value: "",
        key: "",
        modifiers: [],
        to_coordinate: [],
      }),
    ).toEqual({ kind: "hover", ref: "e6", value: "" });

    expect(
      normalizeOptionalInput(networkSchema, {
        url_pattern: "",
        request_id: "",
        limit: 20,
        clear: false,
      }),
    ).toEqual({ limit: 20, clear: false });

    expect(normalizeOptionalInput(screenshotSchema, { region: [], full_page: false })).toEqual({
      full_page: false,
    });
  });

  it("preserves required empties, meaningful empty values, and unknown properties", () => {
    expect(normalizeOptionalInput(consoleSchema, { pattern: "" })).toEqual({ pattern: "" });
    expect(normalizeOptionalInput(actSchema, { kind: "fill", ref: "e1", value: "" })).toEqual({
      kind: "fill",
      ref: "e1",
      value: "",
    });
    expect(normalizeOptionalInput(networkSchema, { bogus: "" })).toEqual({ bogus: "" });
  });
});

describe("validateInput — navigate", () => {
  it("rejects unknown keys and wrong types", () => {
    expect(validateInput(navigateSchema, { url: 5 }).ok).toBe(false);
    expect(validateInput(navigateSchema, { url: "x", bogus: 1 }).ok).toBe(false);
  });
  it("names the accepted property for a wrong one", () => {
    expect(validateInput(navigateSchema, { url: "x", bogus: 1 }).error).toBe("unknown property: bogus; accepted: url");
    expect(validateInput(actSchema, { kind: "type", ref: "e1", text: "a" }).error).toBe("unknown property: text; use value");
    expect(validateInput(actSchema, { kind: "click", x: 1, y: 2 }).error).toBe("unknown property: x; use coordinate [x,y]");
    // A property only another tool takes is not offered here.
    expect(validateInput(navigateSchema, { url: "x", text: "a" }).error).toContain("accepted: url");
  });
});

describe("validateInput — act", () => {
  it("requires kind and enforces the kind enum", () => {
    expect(validateInput(actSchema, {}).ok).toBe(false);
    expect(validateInput(actSchema, { kind: "teleport" }).ok).toBe(false);
    for (const kind of ACT_KINDS) {
      expect(validateInput(actSchema, { kind }).ok).toBe(true);
    }
  });
  it("accepts coordinate arrays of numbers, rejects non-numeric items", () => {
    expect(validateInput(actSchema, { kind: "click", coordinate: [10, 20] }).ok).toBe(true);
    expect(validateInput(actSchema, { kind: "click", coordinate: ["a", "b"] }).ok).toBe(false);
  });
});
