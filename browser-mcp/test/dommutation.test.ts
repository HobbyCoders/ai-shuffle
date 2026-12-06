import { describe, it, expect } from "vitest";
import {
  classifyMutations,
  DEFAULT_MUTATION_THRESHOLDS,
  type MutationStats,
} from "../src/dommutation.js";

function stats(p: Partial<MutationStats>): MutationStats {
  return {
    addedNodes: 0,
    removedNodes: 0,
    attributeChanges: 0,
    characterDataChanges: 0,
    urlChanged: false,
    ...p,
  };
}

describe("classifyMutations", () => {
  it("returns major when the URL changed regardless of node counts", () => {
    expect(classifyMutations(stats({ urlChanged: true }))).toBe("major");
    expect(classifyMutations(stats({ urlChanged: true, addedNodes: 1 }))).toBe("major");
  });

  it("returns major when structural churn hits the threshold", () => {
    const t = DEFAULT_MUTATION_THRESHOLDS.majorNodeThreshold;
    expect(classifyMutations(stats({ addedNodes: t }))).toBe("major");
    expect(classifyMutations(stats({ addedNodes: t - 1, removedNodes: 1 }))).toBe("major");
  });

  it("returns minor for attribute/text-only changes", () => {
    expect(classifyMutations(stats({ attributeChanges: 5 }))).toBe("minor");
    expect(classifyMutations(stats({ characterDataChanges: 2 }))).toBe("minor");
  });

  it("refreshes substantial action text churn, but not a known background ticker", () => {
    expect(classifyMutations(stats({ characterDataChanges: 20, nonBaselineTextChanges: 20 }))).toBe("major");
    expect(classifyMutations(stats({ characterDataChanges: 20, nonBaselineTextChanges: 0 }))).toBe("minor");
  });
});
