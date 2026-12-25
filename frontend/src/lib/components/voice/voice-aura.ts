/**
 * The voice aura: a mound of dots in the theme's accent colour along the bottom edge of the
 * composer (dictation) and the call card (Talk).
 *
 * It answers one question at a glance: what is the voice doing?
 *   listening  a mound that rises with the microphone level
 *   speaking   the same mound on its own speech-like rhythm (the agent talks)
 *   thinking   a band that sweeps from side to side and leaves sparks behind
 *   muted      a thin, grey line: nothing you say arrives
 *   off        the dots fly back into the button they came from, then nothing
 *
 * This file holds the motion and the drawing, free of the DOM, so it can be
 * tested with a fake context. VoiceAura.svelte owns the canvas and the frames.
 */

export type VoiceAuraMode = 'off' | 'listening' | 'speaking' | 'thinking' | 'muted';

export interface AuraPoint { x: number; y: number }

export interface AuraInput {
	/** Size of the surface, in CSS pixels. */
	width: number;
	height: number;
	mode: VoiceAuraMode;
	/** Microphone level, 0 to 1. */
	level: number;
	/** The mouse over the surface; dots reach for it. */
	pointer: AuraPoint | null;
	/** Centre of the button the dots leave from and return to. */
	origin: AuraPoint | null;
	/** Reduced motion: no drift, sweep, sparks or flights. Height still follows the voice. */
	still: boolean;
}

/** What the engine needs of a 2D canvas context. */
export type AuraContext = Pick<CanvasRenderingContext2D,
	'clearRect' | 'fillRect' | 'beginPath' | 'moveTo' | 'lineTo' | 'stroke' | 'createRadialGradient'
	| 'fillStyle' | 'strokeStyle' | 'globalAlpha' | 'lineWidth' | 'lineCap'>;

interface Flight {
	from: AuraPoint;
	to: AuraPoint;
	delay: number;
	duration: number;
	age: number;
	tone: number;
	arriving: boolean;
}

const PITCH = 4;
const DOT = 2.5;
const MAX_MOUND = 52;
const REST_MOUND = 9;
const FLIGHTS = 32;
const SPARKS = 34;

/** 8x8 ordered dither: neighbouring dots light up far apart, so edges read as a weave. */
const BAYER = (() => {
	let matrix = [[0]];
	while (matrix.length < 8) {
		const n = matrix.length;
		matrix = Array.from({ length: n * 2 }, (_, y) => Array.from({ length: n * 2 }, (_, x) =>
			4 * matrix[y % n][x % n] + [[0, 2], [3, 1]][y < n ? 0 : 1][x < n ? 0 : 1]));
	}
	return matrix.map((row) => row.map((value) => (value + 0.5) / 64));
})();

export type Rgb = readonly [number, number, number];
/** The theme colours the dots are made of. */
export interface AuraTheme { primary: Rgb; foreground: Rgb; card: Rgb; muted: Rgb }
const mix = (a: Rgb, b: Rgb, share: number): Rgb =>
	[0, 1, 2].map((i) => Math.round(a[i] + (b[i] - a[i]) * share)) as unknown as Rgb;

/** Steps in the run of shades from the deepest to the brightest. */
const SHADES = 16;
/**
 * Every colour is a shade of the theme's accent: sunk into the surface at 0,
 * the accent itself at 0.5, lifted towards the text colour at 1. `grey` turns
 * them all to the theme's muted text colour.
 */
export function auraShades(theme: AuraTheme, grey = 0): Rgb[] {
	const deep = mix(theme.primary, theme.card, 0.45);
	const hot = mix(theme.primary, theme.foreground, 0.42);
	return Array.from({ length: SHADES + 1 }, (_, i) => {
		const tone = (i / SHADES) * 2;
		const shade = tone < 1 ? mix(deep, theme.primary, tone) : mix(theme.primary, hot, tone - 1);
		return mix(shade, theme.muted, grey);
	});
}

const clamp = (value: number, low = 0, high = 1) => Math.min(high, Math.max(low, value));
/** Frame-rate independent easing towards a target. */
const approach = (value: number, target: number, rate: number, dt: number) =>
	value + (target - value) * (1 - Math.exp(-rate * dt));
const bump = (distance: number, width: number) => Math.exp(-((distance / width) ** 2));
/** A stable pseudo-random number in [0, 1) for a pair of integers. */
const hash = (a: number, b: number) => {
	const s = Math.sin(a * 127.1 + b * 311.7) * 43758.5453;
	return s - Math.floor(s);
};

/**
 * One level for both dictation paths. They publish different `level` scales
 * (spectrum energy and waveform RMS) but the same bands, so read the bands.
 */
export function levelFromBands(bands: ArrayLike<number>): number {
	if (!bands.length) return 0;
	let sum = 0;
	for (let i = 0; i < bands.length; i++) sum += bands[i] * bands[i];
	return clamp((Math.sqrt(sum / bands.length) - 0.08) / 0.4);
}

/**
 * What a call's aura shows. While nothing you say arrives, that is what it says,
 * whatever else goes on: the same order as the card's status line (#1824).
 */
export function callAuraMode(call: {
	status: string;
	micMuted?: boolean;
	micProblem?: boolean;
	agentSpeaking?: boolean;
	userSpeaking?: boolean;
	working?: boolean;
}): VoiceAuraMode {
	if (call.status === 'connecting' || call.status === 'reconnecting') return 'thinking';
	if (call.status !== 'live') return 'off';
	if (call.micMuted || call.micProblem) return 'muted';
	if (call.agentSpeaking) return 'speaking';
	if (call.userSpeaking) return 'listening';
	return call.working ? 'thinking' : 'listening';
}

export function createVoiceAura(random: () => number = Math.random) {
	const phase = random() * Math.PI * 2;
	let time = 0;
	let mode: VoiceAuraMode = 'off';
	let width = 0;
	let height = 0;
	let level = 0;
	/** How much of the aura is there: 0 gone, 1 fully formed. */
	let presence = 0;
	/** 0 mound, 1 sweep. */
	let sweep = 0;
	let sweepClock = 0;
	let dim = 0;
	let reach = 0;
	let pointer: AuraPoint = { x: 0, y: 0 };
	let still = false;
	let flights: Flight[] = [];
	/** Seconds the mound waits for the first dots to land. */
	let hold = 0;
	let envelope = new Float32Array(0);
	let heat = new Float32Array(0);

	/** A column's shade, 0 deep to 1 bright: slow waves of light run along the mound. */
	const toneAt = (x: number) => {
		const along = x / Math.max(1, width);
		return 0.5 + 0.13 * Math.sin(along * 9 - time * 0.9 + phase) + 0.09 * Math.sin(along * 17 + time * 0.6);
	};

	function moundAt(x: number, peak: number): number {
		const centre = width * (0.5 + 0.045 * Math.sin(time * 0.45));
		const spread = Math.min(width * 0.26, 210) * (0.85 + 0.3 * level);
		const distance = x - centre;
		const ripple = 1 + 0.13 * Math.sin(x * 0.026 + time * 1.7) + 0.09 * Math.sin(x * 0.061 - time * 2.6);
		return peak * (0.86 * bump(distance, spread) + 0.14 * bump(distance, spread * 1.9)) * ripple;
	}

	function shape(dt: number) {
		const columns = Math.ceil(width / PITCH);
		if (envelope.length !== columns) {
			envelope = new Float32Array(columns);
			heat = new Float32Array(columns);
		}
		const room = Math.min(MAX_MOUND, height * 0.5);
		const peak = (REST_MOUND + (room - REST_MOUND) * level) * (1 - 0.65 * dim);
		const band = Math.min(16, height * 0.2);
		const head = still ? width / 2 : width * (0.5 - 0.5 * Math.cos(sweepClock * Math.PI / 0.95));
		const reachOut = still ? width : Math.min(width * 0.2, 130);
		const cooling = Math.exp(-dt / 0.5);
		for (let column = 0; column < columns; column++) {
			const x = (column + 0.5) * PITCH;
			const near = Math.exp(-(((x - head) / reachOut) ** 4));
			heat[column] = Math.max(heat[column] * cooling, near * sweep);
			// At either end the band runs up the wall before it turns back.
			const wall = Math.min(x, width - x);
			const climb = still ? 0 : 30 * Math.exp(-wall / 9) * near * bump(Math.min(head, width - head), 36);
			envelope[column] = moundAt(x, peak) * (1 - sweep) + (band * near + climb) * sweep;
		}
	}

	function launch(arriving: boolean, origin: AuraPoint) {
		const lit: number[] = [];
		if (!arriving) envelope.forEach((h, column) => { if (h > PITCH / 2) lit.push(column); });
		if (!arriving && !lit.length) return;
		for (let i = 0; i < FLIGHTS; i++) {
			const spot = arriving
				? { x: width * clamp(0.5 + (random() + random() - 1) * 0.42), y: height - PITCH * (0.5 + Math.floor(random() * 3)) }
				: (() => {
					const column = lit[Math.floor(random() * lit.length)];
					return { x: (column + 0.5) * PITCH, y: height - random() * Math.max(PITCH, envelope[column]) };
				})();
			flights.push({
				from: arriving ? origin : spot,
				to: arriving ? spot : origin,
				delay: random() * (arriving ? 0.28 : 0.16),
				duration: 0.4 + random() * 0.28,
				age: 0,
				tone: toneAt(spot.x) + random() * 0.3,
				arriving
			});
		}
	}

	/** Advance by `dt` seconds. False once there is nothing left to draw. */
	function step(dt: number, input: AuraInput): boolean {
		width = input.width;
		height = input.height;
		still = input.still;
		const previous = mode;
		mode = input.mode;
		if (previous === 'off' && mode !== 'off') {
			flights = [];
			if (presence < 0.05) { level = 0; sweep = mode === 'thinking' ? 1 : 0; sweepClock = 0.95; }
			if (input.origin && !still) { launch(true, input.origin); hold = 0.3; }
		} else if (previous !== 'off' && mode === 'off') {
			flights = [];
			hold = 0;
			if (input.origin && !still) launch(false, input.origin);
		}
		if (!still) time += dt;
		// Start each sweep from the middle, where the mound was.
		if (previous !== 'thinking' && mode === 'thinking' && previous !== 'off') sweepClock = 0.475;
		if (mode === 'thinking') sweepClock += dt;

		const speech = still ? 0.45 : clamp(0.48 + 0.26 * Math.sin(time * 5.1) * Math.sin(time * 1.7 + 1) + 0.16 * Math.sin(time * 9.3), 0.12);
		const target = mode === 'listening' ? clamp(input.level) : mode === 'speaking' ? speech : 0;
		level = approach(level, target, target > level ? 16 : 5, dt);
		sweep = approach(sweep, mode === 'thinking' ? 1 : 0, 6, dt);
		dim = approach(dim, mode === 'muted' ? 1 : 0, 7, dt);
		hold = Math.max(0, hold - dt);
		if (mode === 'off') presence = still ? 0 : approach(presence, 0, 9, dt);
		else if (!hold) presence = still ? 1 : approach(presence, 1, 4.5, dt);

		const reaching = !still && !!input.pointer && mode !== 'off' && mode !== 'muted';
		if (reaching && input.pointer) {
			const follow = reach < 0.02 ? 1 : 1 - Math.exp(-14 * dt);
			pointer = {
				x: pointer.x + (input.pointer.x - pointer.x) * follow,
				y: pointer.y + (input.pointer.y - pointer.y) * follow
			};
		}
		reach = approach(reach, reaching ? 1 : 0, 8, dt);

		for (const flight of flights) flight.age += dt;
		flights = flights.filter((flight) => flight.age < flight.delay + flight.duration);
		shape(dt);
		return mode !== 'off' || presence > 0.02 || flights.length > 0;
	}

	function draw(ctx: AuraContext, theme: AuraTheme) {
		ctx.clearRect(0, 0, width, height);
		const shades = auraShades(theme, dim).map((shade) => shade.join(', '));
		const paint = (tone: number, alpha = 1) =>
			`rgba(${shades[Math.round(clamp(tone) * SHADES)]}, ${alpha})`;

		// A soft light behind the dots: wide, overlapping lamps, so none shows on its own.
		if (presence > 0.05) {
			const lamps = Math.max(8, Math.round(width / 40));
			for (let i = 0; i < lamps; i++) {
				const x = ((i + 0.5) / lamps) * width;
				const tall = envelope[Math.min(envelope.length - 1, Math.floor(x / PITCH))] ?? 0;
				if (tall < 3) continue;
				const radius = 46 + tall * 0.7;
				const light = ctx.createRadialGradient(x, height, 0, x, height, radius);
				const glow = 0.09 * presence * clamp(tall / 26);
				light.addColorStop(0, paint(0.5, glow));
				light.addColorStop(0.5, paint(0.5, glow * 0.4));
				light.addColorStop(1, paint(0.5, 0));
				ctx.fillStyle = light;
				ctx.fillRect(x - radius, height - radius, radius * 2, radius);
			}
		}

		const visible = 1 - 0.45 * dim;
		const missing = 1 - presence;
		for (let column = 0; column < envelope.length; column++) {
			const tall = envelope[column];
			const x = (column + 0.5) * PITCH;
			const tone = toneAt(x);
			const rows = Math.min(Math.ceil(height / PITCH), Math.max(Math.ceil(tall / PITCH), heat[column] > 0.04 ? 4 : 0));
			for (let row = 0; row < rows; row++) {
				const y = (row + 0.5) * PITCH;
				const depth = tall > 0 ? (tall - y) / tall : -1;
				const threshold = BAYER[row % 8][column % 8];
				let lit = depth > 0 && depth * 1.55 + 0.04 > threshold + missing;
				if (!lit && sweep > 0.05 && heat[column] > 0.04) {
					// Sparks the sweep leaves behind, thinning out as they cool.
					const flicker = hash(column * 7 + row, Math.floor(time * 5 + hash(column, row) * 5));
					lit = flicker < heat[column] * 0.3 * (1 - row / 5) * presence;
				}
				if (lit) {
					// The rim sinks into the surface and a bright seam runs between rim and core.
					const seam = depth > 0 ? bump(depth - 0.5, 0.14) : 0.4;
					ctx.globalAlpha = visible * (mode === 'off' ? presence : 1);
					ctx.fillStyle = paint(tone - 0.35 * clamp(1 - depth * 1.7) + 0.45 * seam);
					ctx.fillRect(x - DOT / 2, height - y - DOT / 2, DOT, DOT);
				} else if (depth > 0) {
					ctx.globalAlpha = 0.22 * presence * visible;
					ctx.fillStyle = paint(tone - 0.2);
					ctx.fillRect(x - 0.5, height - y - 0.5, 1, 1);
				}
			}
		}

		if (reach > 0.02) drawReach(ctx, paint);
		drawFlights(ctx, paint);
		ctx.globalAlpha = 1;
	}

	type Paint = (tone: number, alpha?: number) => string;

	/** Dots lifted out of the mound towards the mouse, thinning to a tip under it. */
	function drawReach(ctx: AuraContext, paint: Paint) {
		const base = envelope[clamp(Math.floor(pointer.x / PITCH), 0, envelope.length - 1)] ?? 0;
		const lift = Math.min(height - pointer.y, 84) - base * 0.5;
		if (lift <= PITCH) return;
		for (let i = 0; i < SPARKS; i++) {
			const climb = (hash(i, 1) + time * (0.18 + 0.22 * hash(i, 2))) % 1;
			const spread = 3 + 20 * (1 - climb) ** 1.6;
			const x = pointer.x + (hash(i, 3) * 2 - 1) * spread + Math.sin(time * 4 + i) * 1.2;
			const y = height - base * 0.5 - lift * climb * reach;
			ctx.globalAlpha = reach * presence * (1 - climb ** 3) * (0.55 + 0.45 * hash(i, 4));
			ctx.fillStyle = paint(0.4 + 0.3 * climb + 0.3 * hash(i, 5));
			ctx.fillRect(x - DOT / 2, y - DOT / 2, DOT, DOT);
		}
	}

	function drawFlights(ctx: AuraContext, paint: Paint) {
		ctx.lineWidth = 1.2;
		ctx.lineCap = 'round';
		for (const flight of flights) {
			const progress = (flight.age - flight.delay) / flight.duration;
			if (progress <= 0) continue;
			const ease = (u: number) => (flight.arriving ? 1 - (1 - clamp(u)) ** 3 : clamp(u) ** 2.4);
			const at = (u: number) => ({
				x: flight.from.x + (flight.to.x - flight.from.x) * ease(u),
				y: flight.from.y + (flight.to.y - flight.from.y) * ease(u)
			});
			const now = at(progress);
			const tail = at(progress - 0.12);
			ctx.globalAlpha = flight.arriving ? clamp(progress * 5) : clamp((1 - progress) * 5);
			ctx.strokeStyle = paint(flight.tone, 0.55);
			ctx.beginPath();
			ctx.moveTo(tail.x, tail.y);
			ctx.lineTo(now.x, now.y);
			ctx.stroke();
			ctx.fillStyle = paint(flight.tone + 0.25);
			ctx.fillRect(now.x - DOT / 2, now.y - DOT / 2, DOT, DOT);
		}
	}

	return {
		step,
		draw,
		/** Nothing is moving fast: a quiet microphone needs half the frames. */
		get calm() { return !flights.length && reach < 0.02 && level < 0.06 && sweep < 0.02 && presence > 0.98; },
		/** Dot-mound height per column, in pixels (tests). */
		get envelope(): ArrayLike<number> { return envelope; },
		get flights() { return flights.length; }
	};
}

export type VoiceAuraEngine = ReturnType<typeof createVoiceAura>;
