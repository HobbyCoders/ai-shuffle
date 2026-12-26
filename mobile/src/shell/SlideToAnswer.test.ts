/**
 * The slider's two labels name what an answer covers, so the resting knob must
 * never lie over them. jsdom has no layout: the rule is read from the styles.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

const source = readFileSync(resolve(process.cwd(), 'src/shell/SlideToAnswer.svelte'), 'utf8');
const rule = (selector: string) => source.slice(source.indexOf(`\t${selector} {`), source.indexOf('\t}', source.indexOf(`\t${selector} {`)));

describe('SlideToAnswer labels', () => {
	it('start clear of the resting knob and wrap, on any rail width', () => {
		// The knob rests 4px in from the rail's edge.
		const pad = Number(/padding: 6px 16px 6px calc\(var\(--knob\) \+ (\d+)px\)/.exec(rule('.rail-label'))?.[1]);
		expect(pad).toBeGreaterThanOrEqual(4);
		expect(rule('.rail-label') + rule('.rail-end')).not.toMatch(/white-space: nowrap|overflow: hidden|text-overflow/);
	});
});
