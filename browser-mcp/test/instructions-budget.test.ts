/**
 * The Claude Code CLI delivers only the first 4,096 characters of an MCP
 * server's instructions. The whole text must fit under TOTAL_BUDGET, the first
 * CORE_BUDGET characters must hold a complete core of the rules an agent needs
 * most, and guidance that belongs to one tool lives in that tool's description.
 */
import { describe, expect, it } from "vitest";
import { TOTAL_BUDGET, SERVER_INSTRUCTIONS } from "../src/instructions.js";

const coreEnd = SERVER_INSTRUCTIONS.indexOf("\n\nACT RESULT\n");
const core = SERVER_INSTRUCTIONS.slice(0, coreEnd);

describe("server instructions budget", () => {
  it("fits whole under the CLI cut and ends complete", () => {
    expect(TOTAL_BUDGET).toBeLessThan(4096);
    expect(SERVER_INSTRUCTIONS.length).toBeLessThanOrEqual(TOTAL_BUDGET);
    expect(SERVER_INSTRUCTIONS).toMatch(/\.$/);
  });
});
