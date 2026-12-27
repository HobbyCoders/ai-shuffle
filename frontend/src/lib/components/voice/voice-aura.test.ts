import { render } from '@testing-library/svelte';
import { fromStore, writable } from 'svelte/store';
import { describe, expect, it, vi } from 'vitest';
import VoiceAura from './VoiceAura.svelte';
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

	it('holds still under reduced motion but still follows the voice', () => {
		const engine = aura();
		const still = true;
		run(engine, 1, { still });
		const resting = Array.from(engine.envelope);
		run(engine, 1, { still });
		Array.from(engine.envelope).forEach((height, i) => expect(height).toBeCloseTo(resting[i], 3));
		run(engine, 1, { still, level: 1 });
		expect(tallest(engine)).toBeGreaterThan(Math.max(...resting) * 3);
		engine.step(1 / 60, { ...INPUT, still, mode: 'off', origin: { x: 1, y: 1 } });
		expect(engine.flights).toBe(0);
	});
});

/** A repeatable run of random numbers. */
function seeded() {
	let state = 7;
	return () => (state = (state * 16807) % 2147483647) / 2147483647;
}
type Dot = { x: number; y: number };
function drawn(engine: ReturnType<typeof aura>): Dot[] {
	const { ctx, dots } = recorder();
	engine.draw(ctx, THEME);
	return dots;
}
const key = (dot: Dot) => `${dot.x},${dot.y}`;

describe('the mouse over the dots', () => {
	/** One aura under the mouse and one without, otherwise the same to the frame. */
	function twins(input: Partial<AuraInput> = {}) {
		const touched = createVoiceAura(seeded());
		const alone = createVoiceAura(seeded());
		const both = (seconds: number, change: Partial<AuraInput> = {}, each?: () => void) => {
			for (let i = 0; i < Math.round(seconds * 60); i++) {
				touched.step(1 / 60, { ...INPUT, ...input, ...change });
				alone.step(1 / 60, { ...INPUT, ...input, ...change, pointer: null });
				each?.();
			}
		};
		/** The mouse goes to and fro through the middle of the mound. */
		const stir = (seconds: number, speed = 600, change: Partial<AuraInput> = {}, each?: () => void) => {
			for (let i = 0; i < Math.round(seconds * 60); i++) {
				const along = (i / 60 * speed) % 400;
				both(1 / 60, { ...change, pointer: { x: 250 + Math.min(along, 400 - along), y: 90 } }, each);
			}
		};
		both(2);
		return { touched, alone, both, stir };
	}

	it('pulls dots out of the mound and never adds one', () => {
		const { touched, alone, stir } = twins({ level: 0.7 });
		let most = 0;
		stir(2, 600, {}, () => {
			expect(drawn(touched).length).toBe(drawn(alone).length);
			most = Math.max(most, touched.loose);
		});
		expect(most).toBeGreaterThan(15);
	});

	it('leaves the places of loose dots empty', () => {
		const { touched, alone, stir } = twins({ level: 0.7 });
		stir(1);
		const now = new Set(drawn(touched).map(key));
		const gone = drawn(alone).filter((dot) => !now.has(key(dot)));
		expect(touched.loose).toBeGreaterThan(0);
		expect(gone).toHaveLength(touched.loose);
	});

	it.each([
		['the mouse rests', { pointer: { x: 350, y: 90 } }],
		['the mouse leaves', { pointer: null }]
	])('gets every dot back when %s, and calms down', (_name, after) => {
		const { touched, alone, both, stir } = twins({ level: 0.7 });
		stir(1);
		both(2, after, () => expect(drawn(touched).length).toBe(drawn(alone).length));
		expect(touched.loose).toBe(0);
		expect(drawn(touched).map(key)).toEqual(drawn(alone).map(key));
		both(2, { ...after, level: 0 });
		expect(touched.calm).toBe(true);
	});

	it('lands dots in the mound that is left when the voice falls silent', () => {
		const { touched, alone, both, stir } = twins({ level: 0.7 });
		stir(1);
		const out = touched.loose;
		let spare = 0;
		// A dot with no place left near its own fades out; the others all find one.
		both(2, { pointer: null, level: 0 }, () => { spare = Math.max(spare, drawn(touched).length - drawn(alone).length); });
		expect(spare).toBeLessThan(out / 10);
		expect(touched.loose).toBe(0);
		expect(drawn(touched).map(key)).toEqual(drawn(alone).map(key));
	});

	it('pulls more the faster it moves, up to a limit', () => {
		const most = (speed: number) => {
			const { touched, stir } = twins({ level: 0.7 });
			let count = 0;
			stir(1.5, speed, {}, () => { count = Math.max(count, touched.loose); });
			return count;
		};
		const [slow, quick, wild] = [most(60), most(500), most(20000)];
		expect(slow).toBeGreaterThan(0);
		expect(quick).toBeGreaterThan(slow * 2);
		expect(wild).toBeLessThanOrEqual(110);
	});

	it('pulls nothing from far above, while muted or under reduced motion', () => {
		const { touched, both } = twins();
		for (let i = 0; i < 60; i++) both(1 / 60, { pointer: { x: 250 + i * 4, y: 20 } }, () => expect(touched.loose).toBe(0));
		for (const input of [{ mode: 'muted' }, { still: true }] as const) {
			const pair = twins({ level: 0.7, ...input });
			pair.stir(1, 600, {}, () => expect(pair.touched.loose).toBe(0));
		}
	});

	it('sends loose dots home on mute, and into the button when it goes off', () => {
		const { touched, both, stir } = twins({ level: 0.7 });
		stir(1);
		both(2.5, { mode: 'muted' });
		expect(touched.loose).toBe(0);
		stir(1);
		const out = touched.loose;
		expect(out).toBeGreaterThan(0);
		touched.step(1 / 60, { ...INPUT, mode: 'off', origin: { x: 660, y: 80 } });
		expect(touched.loose).toBe(0);
		expect(touched.flights).toBeGreaterThanOrEqual(out);
		expect(run(touched, 2, { mode: 'off' })).toBe(false);
	});

	it('ends with loose dots out and no button to fly to', () => {
		const { touched, stir } = twins({ level: 0.7 });
		stir(1);
		expect(touched.loose).toBeGreaterThan(0);
		expect(run(touched, 2, { mode: 'off' })).toBe(false);
		expect(touched.loose).toBe(0);
	});

	it('keeps its dots through a resize', () => {
		const { touched, alone, both, stir } = twins({ level: 0.7 });
		stir(1);
		both(0.5, { width: 300, height: 60 }, () => expect(drawn(touched).length).toBe(drawn(alone).length));
	});
});

it('follows the mouse on a surface that is bound after the dots start', async () => {
	vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
	const late = writable<HTMLElement | undefined>();
	const bound = fromStore(late);
	const { rerender } = render(VoiceAura, { mode: 'listening', surface: () => bound.current });
	const card = document.createElement('div');
	const listen = vi.spyOn(card, 'addEventListener');
	const release = vi.spyOn(card, 'removeEventListener');
	late.set(card);
	await rerender({});
	expect(listen).toHaveBeenCalledWith('pointermove', expect.any(Function));
	await rerender({ mode: 'off' });
	expect(release).toHaveBeenCalledWith('pointermove', expect.any(Function));
	vi.restoreAllMocks();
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
