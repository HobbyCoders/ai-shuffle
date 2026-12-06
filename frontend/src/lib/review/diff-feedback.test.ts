import { describe, expect, it } from 'vitest';
import type { DiffLine } from '$lib/utils/diff-parser';
import {
	EXCERPT_LIMITS,
	buildExcerpt,
	describeRanges,
	fenceFor,
	rangeChip,
	selectedRanges,
} from './diff-feedback';

const add = (n: number, content = `added ${n}`): DiffLine => ({ type: 'addition', content, oldLineNumber: null, newLineNumber: n });
const del = (n: number, content = `removed ${n}`): DiffLine => ({ type: 'deletion', content, oldLineNumber: n, newLineNumber: null });
const ctx = (o: number, n: number, content = 'same'): DiffLine => ({ type: 'context', content, oldLineNumber: o, newLineNumber: n });

describe('line ranges', () => {
	it('reports old and new spans separately', () => {
		const ranges = selectedRanges([ctx(10, 10), del(11), del(12), add(11), add(12), add(13), ctx(13, 14)]);
		expect(ranges).toEqual({ old: { start: 10, end: 13 }, new: { start: 10, end: 14 } });
		expect(describeRanges(ranges)).toBe('new 10-14, old 10-13');
		expect(rangeChip(ranges)).toBe('L10–14');
	});
});

describe('excerpt bounds', () => {
	it('keeps unified prefixes', () => {
		expect(buildExcerpt([ctx(1, 1, 'a'), del(2, 'b'), add(2, 'c')]).text).toBe(' a\n-b\n+c');
	});
	it('caps line count and counts what it left out', () => {
		const lines = Array.from({ length: EXCERPT_LIMITS.maxLines + 5 }, (_, i) => add(i + 1));
		const excerpt = buildExcerpt(lines);
		expect(excerpt.text.split('\n')).toHaveLength(EXCERPT_LIMITS.maxLines);
		expect(excerpt.omitted).toBe(5);
	});
	it('caps long lines and total size', () => {
		const long = 'x'.repeat(1000);
		const excerpt = buildExcerpt([add(1, long), add(2, long)], { maxLines: 10, maxChars: 300, maxLineChars: 200 });
		expect(excerpt.text).toBe(`+${'x'.repeat(200)}…`);
		expect(excerpt.omitted).toBe(1);
	});
	it('picks a fence longer than any backtick run in the code', () => {
		expect(fenceFor('plain')).toBe('```');
		expect(fenceFor('const s = ```md```;')).toBe('````');
	});
});
