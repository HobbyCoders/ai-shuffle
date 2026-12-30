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
 * A mouse moving through the dots pulls some out of their places and along with
 * it; the places stay empty until the dots fall back in. No dot is ever added.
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
	/** The mouse over the surface; moving, it pulls dots along. */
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

/** A dot the mouse pulled out of its cell. `up` counts from the bottom edge, like the rows. */
interface LooseDot {
	/** Its place in the mound, empty until it is back. */
	column: number;
	row: number;
	/** The column it was pulled out of. */
	from: number;
	x: number;
	up: number;
	vx: number;
	vup: number;
	/** Where it hangs around the mouse: to the side, and above it or the mound. */
	aside: number;
	above: number;
	/** Seconds the mouse still holds it. */
	grip: number;
	/** How far from its place it can be pulled. */
	tether: number;
	/** Its own share of the spring's stiffness, so no two move alike. */
	spring: number;
	/** 1, falling to 0 when the mound has no place left for it. */
	shown: number;
}

const PITCH = 4;
const DOT = 2.5;
const MAX_MOUND = 52;
const REST_MOUND = 9;
const FLIGHTS = 32;
/** The most dots away from the mound at once. */
const MAX_LOOSE = 110;
/** How near the mouse a dot comes loose, in pixels. */
const GRAB = 18;
/** Cells tried per pixel the mouse travels, and at most per step. */
const TRIES = 1.2;
const MAX_TRIES = 16;
/** How many columns from where it was a loose dot may land. Further off, it fades. */
const STRAY = 20;
/** What a cell of the grid shows. */
const DARK = 0;
const SPARK = 1;
const MOUND = 2;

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
	let still = false;
	let flights: Flight[] = [];
	/** Seconds the mound waits for the first dots to land. */
	let hold = 0;
	let envelope = new Float32Array(0);
	let heat = new Float32Array(0);
	let columns = 0;
	let rows = 0;
	/** Per cell, row by row from the bottom: what it shows, and whether its dot is loose. */
	let cells = new Uint8Array(0);
	let empty = new Uint8Array(0);
	const loose: LooseDot[] = Array.from({ length: MAX_LOOSE }, () => ({
		column: 0, row: 0, from: 0, x: 0, up: 0, vx: 0, vup: 0, aside: 0, above: 0, grip: 0, tether: 0, spring: 1, shown: 1
	}));
	/** The first `pulled` dots of the pool are in use. */
	let pulled = 0;
	/** Where the mouse was a step ago, if it was there. */
	let trail: AuraPoint | null = null;
	/** How briskly the mouse moves, 0 resting to 1. */
	let drag = 0;
	let tries = 0;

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

	function resize() {
		const across = Math.ceil(width / PITCH);
		const tall = Math.ceil(height / PITCH);
		if (across === columns && tall === rows) return;
		if (across !== columns) {
			envelope = new Float32Array(across);
			heat = new Float32Array(across);
		}
		columns = across;
		rows = tall;
		cells = new Uint8Array(columns * rows);
		empty = new Uint8Array(columns * rows);
		for (let i = pulled - 1; i >= 0; i--) {
			const dot = loose[i];
			if (dot.column >= columns || dot.row >= rows) drop(i);
			else if (dot.shown === 1) empty[dot.row * columns + dot.column] = 1;
		}
	}

	function shape(dt: number) {
		resize();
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

	const depthAt = (column: number, row: number) => {
		const tall = envelope[column];
		return tall > 0 ? (tall - (row + 0.5) * PITCH) / tall : -1;
	};

	/** Which cells of the grid are lit. */
	function weave() {
		cells.fill(DARK);
		const missing = 1 - presence;
		for (let column = 0; column < columns; column++) {
			const warm = sweep > 0.05 && heat[column] > 0.04;
			const top = Math.min(rows, Math.max(Math.ceil(envelope[column] / PITCH), warm ? 4 : 0));
			for (let row = 0; row < top; row++) {
				const depth = depthAt(column, row);
				if (depth > 0 && depth * 1.55 + 0.04 > BAYER[row % 8][column % 8] + missing) {
					cells[row * columns + column] = MOUND;
				} else if (warm) {
					// Sparks the sweep leaves behind, thinning out as they cool.
					const flicker = hash(column * 7 + row, Math.floor(time * 5 + hash(column, row) * 5));
					if (flicker < heat[column] * 0.3 * (1 - row / 5) * presence) cells[row * columns + column] = SPARK;
				}
			}
		}
	}

	/** Take a dot out of the pool. */
	function drop(index: number) {
		const dot = loose[index];
		loose[index] = loose[--pulled];
		loose[pulled] = dot;
	}

	/** The mouse passes through: dots near its path come loose, more the further it moves. */
	function pull(hand: AuraPoint | null, dt: number) {
		const from = trail;
		trail = hand;
		if (!hand || !from) { drag = tries = 0; return; }
		const moved = Math.hypot(hand.x - from.x, hand.y - from.y);
		const speed = clamp(moved / Math.max(dt, 0.001) / 160);
		drag = approach(drag, speed, speed > drag ? 30 : 9, dt);
		tries = Math.min(tries + moved * TRIES, MAX_TRIES);
		for (; tries >= 1 && pulled < MAX_LOOSE; tries--) {
			const along = random();
			const turn = random() * Math.PI * 2;
			const off = random() * GRAB;
			const column = Math.floor((from.x + (hand.x - from.x) * along + Math.cos(turn) * off) / PITCH);
			const row = Math.floor((height - from.y - (hand.y - from.y) * along + Math.sin(turn) * off) / PITCH);
			if (column < 0 || column >= columns || row < 0 || row >= rows) continue;
			const cell = row * columns + column;
			if (cells[cell] !== MOUND || empty[cell]) continue;
			empty[cell] = 1;
			const dot = loose[pulled++];
			dot.column = column;
			dot.row = row;
			dot.from = column;
			dot.x = (column + 0.5) * PITCH;
			dot.up = (row + 0.5) * PITCH;
			dot.vx = dot.vup = 0;
			dot.aside = Math.cos(turn) * off;
			dot.above = 3 + random() * 22;
			dot.grip = 0.45 + random() * 0.8;
			dot.tether = 80 + random() * 90;
			dot.spring = 0.7 + random() * 0.6;
			dot.shown = 1;
		}
	}

	/** The mound changed shape under a loose dot: give it the nearest lit place, if one is near. */
	function rehome(dot: LooseDot) {
		empty[dot.row * columns + dot.column] = 0;
		let best = Infinity;
		let place = -1;
		for (let away = 0; away <= STRAY && away * away < best; away++) {
			for (let side = away ? -1 : 1; side <= 1; side += 2) {
				const column = dot.from + away * side;
				if (column < 0 || column >= columns) continue;
				const top = Math.min(rows, Math.ceil(envelope[column] / PITCH));
				for (let row = 0; row < top; row++) {
					const far = away * away + (row - dot.row) ** 2;
					const cell = row * columns + column;
					if (far < best && cells[cell] === MOUND && !empty[cell]) { best = far; place = cell; }
				}
			}
		}
		if (place < 0) return false;
		empty[place] = 1;
		dot.column = place % columns;
		dot.row = Math.floor(place / columns);
		return true;
	}

	/** Loose dots trail behind the mouse on a spring, then on another one back into the mound. */
	function follow(hand: AuraPoint | null, dt: number) {
		for (let i = pulled - 1; i >= 0; i--) {
			const dot = loose[i];
			if (dot.shown === 1 && cells[dot.row * columns + dot.column] !== MOUND && !rehome(dot)) dot.shown = 0.999;
			if (dot.shown < 1) {
				dot.shown -= dt / 0.25;
				if (dot.shown <= 0) { drop(i); continue; }
			}
			const homeX = (dot.column + 0.5) * PITCH;
			const homeUp = (dot.row + 0.5) * PITCH;
			dot.grip -= dt * (1 + 5 * (1 - drag));
			if (!hand || Math.hypot(dot.x - homeX, dot.up - homeUp) > dot.tether) dot.grip = 0;
			const held = hand && dot.grip > 0;
			const toX = held ? hand.x + dot.aside : homeX;
			// Held dots ride clear of the mound, even with the mouse deep inside it, and stay in view.
			const surface = envelope[clamp(Math.floor(dot.x / PITCH), 0, columns - 1)];
			const toUp = held ? Math.min(Math.max(height - hand.y, surface), height - PITCH - dot.above) + dot.above : homeUp;
			const stiffness = (held ? 150 : 48) * dot.spring;
			const damping = Math.exp(-(held ? 1.3 : 1.6) * Math.sqrt(stiffness) * dt);
			dot.vx = (dot.vx + (toX - dot.x) * stiffness * dt) * damping;
			dot.vup = (dot.vup + (toUp - dot.up) * stiffness * dt) * damping;
			dot.x += dot.vx * dt;
			dot.up = Math.max(DOT / 2, dot.up + dot.vup * dt);
			if (!held && dot.shown === 1 && Math.hypot(dot.x - homeX, dot.up - homeUp) < 1.2 && Math.hypot(dot.vx, dot.vup) < 45) {
				empty[dot.row * columns + dot.column] = 0;
				drop(i);
			}
		}
	}

	function letGo() {
		pulled = 0;
		empty.fill(0);
	}

	function launch(arriving: boolean, origin: AuraPoint) {
		const lit: number[] = [];
		if (!arriving) envelope.forEach((h, column) => { if (h > PITCH / 2) lit.push(column); });
		if (!arriving && !lit.length) return;
		// Dots the mouse has out of the mound leave from where they are.
		if (!arriving) for (let i = 0; i < pulled; i++) {
			const { x, up, column } = loose[i];
			flights.push({
				from: { x, y: height - up }, to: origin, delay: 0, duration: 0.4 + random() * 0.28,
				age: 0, tone: toneAt((column + 0.5) * PITCH), arriving
			});
		}
		for (let i = arriving ? 0 : pulled; i < FLIGHTS; i++) {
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
			if (input.origin && !still) { launch(false, input.origin); letGo(); }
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

		for (const flight of flights) flight.age += dt;
		flights = flights.filter((flight) => flight.age < flight.delay + flight.duration);
		shape(dt);
		weave();
		if (still || (mode === 'off' && presence <= 0.02)) letGo();
		const hand = still || mode === 'off' || mode === 'muted' ? null : input.pointer;
		pull(hand, dt);
		follow(hand, dt);
		return mode !== 'off' || presence > 0.02 || flights.length > 0;
	}

	function draw(ctx: AuraContext, theme: AuraTheme) {
		ctx.clearRect(0, 0, width, height);
		const shades = auraShades(theme, dim).map((shade) => shade.join(', '));
		const solid = shades.map((shade) => `rgb(${shade})`);
		const paint = (tone: number, alpha = 1) => {
			const shade = Math.round(clamp(tone) * SHADES);
			return alpha === 1 ? solid[shade] : `rgba(${shades[shade]}, ${alpha})`;
		};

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
		const solidity = visible * (mode === 'off' ? presence : 1);
		for (let column = 0; column < columns; column++) {
			const x = (column + 0.5) * PITCH;
			const tone = toneAt(x);
			const top = Math.min(rows, Math.max(Math.ceil(envelope[column] / PITCH), 4));
			for (let row = 0; row < top; row++) {
				const y = (row + 0.5) * PITCH;
				const cell = row * columns + column;
				if (cells[cell] && !empty[cell]) {
					ctx.globalAlpha = solidity;
					ctx.fillStyle = paint(shadeAt(tone, depthAt(column, row)));
					ctx.fillRect(x - DOT / 2, height - y - DOT / 2, DOT, DOT);
				} else if (depthAt(column, row) > 0) {
					ctx.globalAlpha = 0.22 * presence * visible;
					ctx.fillStyle = paint(tone - 0.2);
					ctx.fillRect(x - 0.5, height - y - 0.5, 1, 1);
				}
			}
		}
		// Loose dots wear the shade of their place, so none changes as it lands.
		for (let i = 0; i < pulled; i++) {
			const dot = loose[i];
			ctx.globalAlpha = solidity * dot.shown;
			ctx.fillStyle = paint(shadeAt(toneAt((dot.column + 0.5) * PITCH), depthAt(dot.column, dot.row)));
			ctx.fillRect(dot.x - DOT / 2, height - dot.up - DOT / 2, DOT, DOT);
		}
		drawFlights(ctx, paint);
		ctx.globalAlpha = 1;
	}

	/** The rim sinks into the surface and a bright seam runs between rim and core. */
	const shadeAt = (tone: number, depth: number) =>
		tone - 0.35 * clamp(1 - depth * 1.7) + 0.45 * (depth > 0 ? bump(depth - 0.5, 0.14) : 0.4);

	type Paint = (tone: number, alpha?: number) => string;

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
		get calm() { return !flights.length && !pulled && level < 0.06 && sweep < 0.02 && presence > 0.98; },
		/** Dot-mound height per column, in pixels (tests). */
		get envelope(): ArrayLike<number> { return envelope; },
		get flights() { return flights.length; },
		/** Dots away from the mound (tests). */
		get loose() { return pulled; }
	};
}

export type VoiceAuraEngine = ReturnType<typeof createVoiceAura>;
