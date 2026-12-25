/**
 * The slider's two labels name what an answer covers, so the resting knob must
 * never lie over them. jsdom has no layout: the rule is read from the styles.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

const source = readFileSync(resolve(process.cwd(), 'src/shell/SlideToAnswer.svelte'), 'utf8');
const rule = (selector: string) => source.slice(source.indexOf(`\t${selector} {`), source.indexOf('\t}', source.indexOf(`\t${selector} {`)));
const px = (css: string, name: string) => Number(new RegExp(`\\b${name}: (\\d+)px`).exec(css)?.[1]);

describe('SlideToAnswer labels', () => {
	it('end short of the resting knob and wrap, on any rail width', () => {
		const end = rule('.rail-end');
		const short = Number(/max-width: calc\(50% - (\d+)px\)/.exec(end)?.[1]);
		// Each side starts 4px in from the rail's edge; the knob reaches half its width past the middle.
		expect(short).toBeGreaterThanOrEqual(px(rule('.knob'), 'width') / 2 + 4);
		expect(end).not.toMatch(/white-space: nowrap|overflow: hidden|text-overflow/);
	});
});
