/**
 * The 7x7 dot matrix of the live activity pill, as pure functions of time.
 *
 * - `pulse`: a ring opens from the centre and fades at the corners (thinking).
 * - `converge`: sparks enter at the edge, walk to the centre and flash there
 *   (working).
 *
 * Both loop seamlessly. A level runs from 0 (unlit) to 1 (hottest).
 */
export type MatrixPattern = 'pulse' | 'converge' | 'idle';

export const MATRIX_SIZE = 7;
const CENTRE = (MATRIX_SIZE - 1) / 2;

export const PULSE_MS = 1333;
/** Just past the corner dots (4.24), so the next ring starts as one leaves. */
const PULSE_REACH = 4.7;
const RING_WIDTH = 0.59;

type Cell = readonly [row: number, col: number];

/** Where each spark enters, and whether it walks along its row or column first. */
const SPARKS: readonly { from: Cell; rowFirst: boolean }[] = [
	{ from: [1, 0], rowFirst: true },
	{ from: [4, 6], rowFirst: true },
	{ from: [5, 0], rowFirst: false },
	{ from: [0, 5], rowFirst: false },
	{ from: [6, 1], rowFirst: true },
	{ from: [2, 6], rowFirst: false }
];
const SPARK_EVERY_MS = 667;
const SPARK_WALK_MS = 2200;
const SPARK_RISE_MS = 70;
const SPARK_FADE_MS = 300;
const SPARK_FLASH_MS = 120;
const RIPPLE_MS = 700;
export const CONVERGE_MS = SPARK_EVERY_MS * SPARKS.length;

export const LOOP_MS: Record<MatrixPattern, number> = { pulse: PULSE_MS, converge: CONVERGE_MS, idle: 0 };

/** A moment of each loop that reads well as a still, for reduced motion. */
export const STILL_MS: Record<MatrixPattern, number> = { pulse: 680, converge: 420, idle: 0 };

function walk({ from, rowFirst }: (typeof SPARKS)[number]): Cell[] {
	let [row, col] = from;
	const cells: Cell[] = [[row, col]];
	const alongRow = () => {
		while (col !== CENTRE) cells.push([row, (col += Math.sign(CENTRE - col))]);
	};
	const alongCol = () => {
		while (row !== CENTRE) cells.push([(row += Math.sign(CENTRE - row)), col]);
	};
	if (rowFirst) { alongRow(); alongCol(); } else { alongCol(); alongRow(); }
	return cells;
}

const PATHS = SPARKS.map(walk);
const DISTANCES = Array.from({ length: MATRIX_SIZE ** 2 }, (_, i) =>
	Math.hypot(Math.floor(i / MATRIX_SIZE) - CENTRE, (i % MATRIX_SIZE) - CENTRE)
);

const mod = (value: number, by: number) => ((value % by) + by) % by;
const bell = (offset: number, width: number) => Math.exp(-(offset * offset) / (2 * width * width));

function pulse(t: number): number[] {
	const radius = PULSE_REACH * (mod(t, PULSE_MS) / PULSE_MS);
	return DISTANCES.map((d) => {
		// The ring before and the ring after, so the loop has no seam.
		const lit = bell(d - radius, RING_WIDTH)
			+ bell(d - radius - PULSE_REACH, RING_WIDTH)
			+ bell(d - radius + PULSE_REACH, RING_WIDTH);
		return Math.min(1, lit) * (1 - 0.09 * d);
	});
}

function converge(t: number): number[] {
	const levels = new Array<number>(MATRIX_SIZE ** 2).fill(0);
	const light = (index: number, level: number) => {
		if (level > levels[index]) levels[index] = level;
	};
	PATHS.forEach((path, n) => {
		const age = mod(t - n * SPARK_EVERY_MS, CONVERGE_MS);
		const step = SPARK_WALK_MS / (path.length - 1);
		path.forEach(([row, col], i) => {
			const since = age - i * step;
			if (since < 0) return;
			const rise = Math.min(1, since / SPARK_RISE_MS);
			// The spark holds its dot until it steps on, then leaves a trail.
			const held = i === path.length - 1 ? SPARK_FLASH_MS : step;
			light(row * MATRIX_SIZE + col, rise * Math.exp(-Math.max(0, since - held) / SPARK_FADE_MS));
		});
		const arrived = age - SPARK_WALK_MS;
		if (arrived >= 0 && arrived < RIPPLE_MS) {
			const phase = arrived / RIPPLE_MS;
			DISTANCES.forEach((d, i) => light(i, 0.6 * (1 - phase) * bell(d - 2.6 * phase, RING_WIDTH)));
		}
	});
	return levels;
}

/** Every dot's level at `t` milliseconds, row by row. */
export function matrixLevels(pattern: MatrixPattern, t: number): number[] {
	if (pattern === 'pulse') return pulse(t);
	if (pattern === 'converge') return converge(t);
	return new Array<number>(MATRIX_SIZE ** 2).fill(0);
}
