import { describe, it, expect } from "vitest";
import { invalidInputRemedy } from "../src/tools/act.js";

describe("action input diagnostics", () => {
  it.each([
    ['locator.press: Unknown key: "Unknown"\nwaiting for aria-ref=e1', /Playwright key/],
    ['locator.fill: Malformed value\nwaiting for aria-ref=e1', /YYYY-MM-DD/],
    ['locator.selectOption: Element is not a <select> element\naria-ref=e1', /combobox\/listbox/],
  ])("classifies input errors before ref call logs", (message, remedy) => {
    expect(invalidInputRemedy(message as string)).toMatch(/^invalid_input:/);
    expect(invalidInputRemedy(message as string)).toMatch(remedy as RegExp);
  });
  it("does not reclassify an overlay timeout", () => {
    expect(invalidInputRemedy("Timeout 2000ms exceeded; aria-ref=e1 intercepts pointer events")).toBeUndefined();
  });
});
