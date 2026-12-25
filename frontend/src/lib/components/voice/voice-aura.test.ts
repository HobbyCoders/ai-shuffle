import { describe, expect, it } from 'vitest';
import { auraShades, callAuraMode, createVoiceAura, levelFromBands, type AuraContext, type AuraInput, type AuraTheme } from './voice-aura';

const INPUT: AuraInput = { width: 700, height: 110, mode: 'listening', level: 0, pointer: null, origin: null, still: false };
const THEME: AuraTheme = { primary: [0, 180, 160], foreground: [235, 235, 235], card: [35, 36, 40], muted: [165, 166, 170] };
const aura = () => createVoiceAura(() => 0.5);

/** Run for `seconds` at 60 frames a second; the last step's answer. */
function run(engine: ReturnType<typeof aura>, seconds: number, input: Partial<AuraInput> = {}): boolean {
	let alive = true;
	for (let i = 0; i < seconds * 60; i++) alive = engine.step(1 / 60, { ...INPUT, ...input });
	return alive;
}
const tallest = (engine: ReturnType<typeof aura>) => Math.max(...Array.from(engine.envelope));
const crest = (engine: ReturnType<typeof aura>) => {
	const heights = Array.from(engine.envelope);
	return heights.indexOf(Math.max(...heights)) / heights.length;
};

/** A context that records where dots land. */
function recorder() {
	const dots: { x: number; y: number }[] = [];
	let lines = 0;
	const ctx = {
		clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() { lines++; },
		fillRect(x: number, y: number, width: number) { if (width > 2 && width < 4) dots.push({ x, y }); },
		createRadialGradient: () => ({ addColorStop() {} }),
		fillStyle: '', strokeStyle: '', globalAlpha: 1, lineWidth: 1, lineCap: 'butt'
	} as unknown as AuraContext;
	return { ctx, dots, lines: () => lines };
}

describe('voice aura colours', () => {
	it('are shades of the theme accent, from the surface to the text colour', () => {
		const shades = auraShades(THEME);
		expect(shades[shades.length >> 1]).toEqual(THEME.primary);
		for (const [red, green, blue] of shades) {
			expect(green).toBeGreaterThanOrEqual(blue);
			expect(blue).toBeGreaterThan(red);
		}
	});

	it('stay neutral on a grey theme and turn to the muted colour with a dead microphone', () => {
		const grey: AuraTheme = { ...THEME, primary: [160, 160, 160], card: [26, 26, 26] };
		for (const [red, green, blue] of auraShades(grey)) expect([green, blue]).toEqual([red, red]);
		for (const shade of auraShades(THEME, 1)) expect(shade).toEqual(THEME.muted);
	});
});

describe('voice aura', () => {
	it('rises with the voice and settles when it stops', () => {
		const engine = aura();
		run(engine, 1);
		const quiet = tallest(engine);
		run(engine, 0.5, { level: 1 });
		const loud = tallest(engine);
		expect(quiet).toBeGreaterThan(0);
		expect(loud).toBeGreaterThan(quiet * 3);
		run(engine, 2);
		expect(tallest(engine)).toBeLessThan(loud / 3);
	});

	it('moves for the agent without a level, and lies low while muted', () => {
		const engine = aura();
		run(engine, 1);
		const quiet = tallest(engine);
		run(engine, 1, { mode: 'speaking' });
		expect(tallest(engine)).toBeGreaterThan(quiet);
		run(engine, 2, { mode: 'muted', level: 1 });
		expect(tallest(engine)).toBeLessThan(quiet);
	});

	it('sweeps from side to side while thinking', () => {
		const engine = aura();
		run(engine, 1);
		run(engine, 1, { mode: 'thinking' });
		const places: number[] = [];
		for (let i = 0; i < 20; i++) { run(engine, 0.1, { mode: 'thinking' }); places.push(crest(engine)); }
		expect(Math.min(...places)).toBeLessThan(0.15);
		expect(Math.max(...places)).toBeGreaterThan(0.85);
	});

	it('flies out of the button, back into it, and then stops', () => {
		const engine = createVoiceAura();
		const origin = { x: 660, y: 80 };
		engine.step(1 / 60, { ...INPUT, origin });
		expect(engine.flights).toBeGreaterThan(0);
		run(engine, 1);
		expect(engine.flights).toBe(0);
		expect(engine.step(1 / 60, { ...INPUT, mode: 'off', origin })).toBe(true);
		expect(engine.flights).toBeGreaterThan(0);
		run(engine, 0.3, { mode: 'off' });
		const { ctx, lines } = recorder();
		engine.draw(ctx, THEME);
		expect(lines()).toBeGreaterThan(0);
		expect(run(engine, 2, { mode: 'off' })).toBe(false);
	});

	it('reaches for the mouse above the mound', () => {
		const engine = aura();
		run(engine, 1);
		const above = (dots: { y: number }[]) => dots.filter((dot) => dot.y < 80).length;
		const before = recorder();
		engine.draw(before.ctx, THEME);
		run(engine, 1, { pointer: { x: 200, y: 40 } });
		const after = recorder();
		engine.draw(after.ctx, THEME);
		expect(above(before.dots)).toBe(0);
		expect(above(after.dots)).toBeGreaterThan(0);
	});

	it('holds still under reduced motion but still follows the voice', () => {
		const engine = aura();
		const still = true;
		run(engine, 1, { still });
		const resting = Array.from(engine.envelope);
		run(engine, 1, { still, pointer: { x: 200, y: 40 } });
		Array.from(engine.envelope).forEach((height, i) => expect(height).toBeCloseTo(resting[i], 3));
		run(engine, 1, { still, level: 1 });
		expect(tallest(engine)).toBeGreaterThan(Math.max(...resting) * 3);
		engine.step(1 / 60, { ...INPUT, still, mode: 'off', origin: { x: 1, y: 1 } });
		expect(engine.flights).toBe(0);
	});
});

it('reads one level from the bands both dictation paths publish', () => {
	expect(levelFromBands([])).toBe(0);
	expect(levelFromBands(new Array(28).fill(0.05))).toBe(0);
	expect(levelFromBands(new Float32Array(28).fill(0.3))).toBeCloseTo(0.55);
	expect(levelFromBands(new Array(28).fill(1))).toBe(1);
});

it.each([
	[{ status: 'connecting' }, 'thinking'],
	[{ status: 'reconnecting', userSpeaking: true }, 'thinking'],
	[{ status: 'live' }, 'listening'],
	[{ status: 'live', agentSpeaking: true }, 'speaking'],
	[{ status: 'live', micMuted: true }, 'muted'],
	[{ status: 'live', micMuted: true, agentSpeaking: true }, 'muted'],
	// Never a healthy look while the microphone is not reaching the call (#1824).
	[{ status: 'live', micProblem: true, userSpeaking: true }, 'muted'],
	[{ status: 'live', micProblem: true, working: true }, 'muted'],
	[{ status: 'live', working: true }, 'thinking'],
	[{ status: 'live', working: true, userSpeaking: true }, 'listening'],
	[{ status: 'ended' }, 'off'],
	[{ status: 'idle', working: true }, 'off'],
] as const)('shows call state %o as %s', (call, expected) => {
	expect(callAuraMode(call)).toBe(expected);
});
