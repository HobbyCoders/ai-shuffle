/** Flight recorder: embedded analyzer sync, Node driver helpers and browser_record wiring (no browser). */
import { describe, it, expect } from "vitest";
import { EventEmitter } from "node:events";
import {
  clearThrottle,
  contactSheetHtml,
  pickKeyframes,
  recorderSource,
  resumeScript,
  startScreencast,
} from "../src/recorder/driver.js";
import { stepLabel } from "../src/tools/record.js";
import { createHash } from "node:crypto";

describe("recorderSource", () => {
  it("composes the exact script origin/main 3efcd7601 committed as flight-recorder.js", () => {
    expect(createHash("sha256").update(recorderSource()).digest("hex"))
      .toBe("29a8ad84b53219e2ef03abe4c347db21815b2dd37beb7d999ed9f15ba54c8d64");
  });
});

describe("resumeScript", () => {
  it("appends a resume call whose config cannot close the script tag or break out", () => {
    const script = resumeScript({ id: "fr-1", startEpoch: 5, opts: { selectors: ["x=</script><b>"] } });
    expect(script.startsWith(recorderSource())).toBe(true);
    expect(script).not.toContain("</script>");
    expect(script).toContain('"id":"fr-1"');
    expect(() => new Function(script)).not.toThrow();
  });
});

class FakeCdp extends EventEmitter {
  calls: Array<[string, unknown]> = [];
  fail = new Set<string>();
  async send(method: string, params?: unknown) {
    this.calls.push([method, params]);
    if (this.fail.has(method)) throw new Error(`${method} failed`);
    return {};
  }
}

describe("throttling", () => {
  it("finishes cleanup even when a step fails", async () => {
    const cdp = new FakeCdp();
    cdp.fail.add("Emulation.setCPUThrottlingRate");
    const errors = await clearThrottle(cdp, { cpu: 4, network: "4g" });
    expect(errors).toHaveLength(1);
    expect(cdp.calls.map(([m]) => m)).toContain("Network.disable");
  });
});

describe("screencast collection", () => {
  it("acks every frame and thins frames evenly past the byte budget", async () => {
    const cdp = new FakeCdp();
    const cast = await startScreencast(cdp, { maxChars: 1000 });
    for (let i = 0; i < 40; i += 1) {
      cdp.emit("Page.screencastFrame", { sessionId: i, data: "x".repeat(100), metadata: { timestamp: 1000 + i / 100 } });
    }
    const frames = await cast.stop();
    expect(cdp.calls.filter(([m]) => m === "Page.screencastFrameAck")).toHaveLength(40);
    expect(frames.length).toBeLessThanOrEqual(10);
    expect(frames[0].ts).toBe(1_000_000);
    expect(frames[frames.length - 1].ts).toBeCloseTo(1_000_390, 0);
    expect(cast.stats()).toMatchObject({ received: 40 });
    expect(cdp.calls.map(([m]) => m)).toContain("Page.stopScreencast");
    expect(cdp.listenerCount("Page.screencastFrame")).toBe(0);
  });
});

describe("pickKeyframes", () => {
  const startedAt = 10_000;
  const rec = {
    startedAt,
    timeline: [
      { t: 0, kind: "state", changes: { surface: "new" } },
      { t: 5, kind: "mark", label: "go" },
      { t: 100, kind: "state", changes: { surface: "active" } },
      { t: 116, kind: "state", changes: { surface: "new" } },
      { t: 400, kind: "state", changes: { messages: "1" } },
      { t: 600, kind: "state", changes: { surface: "active" } },
    ],
    anomalies: [{ kind: "reversal", field: "surface", indices: [2, 3], t: [100, 116], message: "" }],
  };
  const frame = (t: number, data: string) => ({ ts: startedAt + t, data, width: 1440, height: 900 });

  it("takes the first frame after each change and labels anomalies", () => {
    const frames = [frame(1, "a"), frame(104, "b"), frame(120, "c"), frame(605, "e")];
    const picked = pickKeyframes(rec as never, frames);
    expect(picked.map((k) => [k.index, k.data, k.repaint, k.flags])).toEqual([
      [0, "a", true, []],
      [2, "b", true, ["reversal(surface)"]],
      [3, "c", true, ["reversal(surface)"]],
      [5, "e", true, []],
    ]);
    expect(picked[1].fields).toBe("surface=active");
  });

  it("shows a state that did not repaint with the last frame, only when an anomaly points at it", () => {
    const frames = [frame(1, "a"), frame(104, "b"), frame(120, "c")];
    expect(pickKeyframes(rec as never, frames).find((k) => k.index === 4)).toBeUndefined();
    const flagged = { ...rec, anomalies: [...rec.anomalies, { kind: "errors", indices: [4], t: [400, 400], message: "" }] };
    expect(pickKeyframes(flagged as never, frames).find((k) => k.index === 4)).toMatchObject({ data: "c", repaint: false, flags: ["errors"] });
  });

  it("caps the count but keeps anomaly frames", () => {
    const many = { ...rec, timeline: [...rec.timeline] } as { startedAt: number; timeline: Array<Record<string, unknown>>; anomalies: unknown[] };
    const frames = [frame(1, "a"), frame(104, "b"), frame(120, "c"), frame(605, "e")];
    for (let i = 0; i < 30; i += 1) {
      many.timeline.push({ t: 700 + i * 50, kind: "state", changes: { n: String(i) } });
      frames.push(frame(702 + i * 50, `n${i}`));
    }
    const picked = pickKeyframes(many as never, frames, { max: 5 });
    expect(picked).toHaveLength(5);
    expect(picked.map((k) => k.index)).toEqual(expect.arrayContaining([2, 3]));
  });
});

describe("contact sheet", () => {
  const keyframes = [
    { index: 2, t: 100, fields: 'surface=active <b>', flags: ["reversal(surface)"], approximate: false, repaint: true, data: "AAAA", width: 390, height: 844, frame_ms: 104 },
  ];
  it("renders an escaped self-contained grid", () => {
    const html = contactSheetHtml(keyframes as never, { title: "a <title>" });
    expect(html).toContain('src="data:image/jpeg;base64,AAAA"');
    expect(html).toContain("surface=active &lt;b&gt;");
    expect(html).toContain("a &lt;title&gt;");
    expect(html).not.toMatch(/<script/i);
  });
});

describe("browser_record wiring", () => {
  it("labels acting steps without their typed values or URL queries", () => {
    expect(stepLabel("browser_act", { kind: "click", ref: "e12" })).toBe("act click e12");
    expect(stepLabel("browser_act", { kind: "type", ref: "e3", value: "my password" })).toBe("act type e3");
    expect(stepLabel("browser_act", { kind: "key", key: "Enter" })).toBe("act key Enter");
    expect(stepLabel("browser_act", { kind: "click", coordinate: [10, 20] })).toBe("act click @10,20");
    expect(stepLabel("browser_navigate", { url: "http://h:1/a/b?token=secret#x" })).toBe("navigate http://h:1/a/b?…");
    expect(stepLabel("browser_eval", { code: "secret()" })).toBe("eval");
    expect(stepLabel("browser_resize", { width: 390, height: 844 })).toBe("resize 390x844");
    expect(stepLabel("browser_snapshot", {})).toBeUndefined();
    expect(stepLabel("browser_record", { action: "stop" })).toBeUndefined();
  });
});
