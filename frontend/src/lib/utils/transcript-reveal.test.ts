import { afterEach, describe, expect, it, vi } from 'vitest';
import { revealInTranscript } from './transcript-reveal';

/** A transcript 100 to 700 on screen whose top 40px are covered, with a 20px row in it. */
function rowAt(top: number) {
	document.body.innerHTML = '<div role="log" style="scroll-padding-top: 40px"><p></p></div>';
	const log = document.querySelector('div')!, row = document.querySelector('p')!;
	const calls: string[] = [];
	log.getBoundingClientRect = () => ({ top: 100, height: 600 }) as DOMRect;
	row.getBoundingClientRect = () => ({ top, height: 20 }) as DOMRect;
	log.addEventListener('wheel', (e) => calls.push(`wheel ${Math.sign(e.deltaY)}`));
	row.scrollIntoView = vi.fn(() => { calls.push('scroll'); });
	return { row, calls };
}

describe('revealInTranscript', () => {
	afterEach(() => { document.body.innerHTML = ''; });

	it.each<[string, ScrollLogicalPosition & ('start' | 'center'), number, string[]]>([
		['tells the transcript first when the row is above the view', 'start', -500, ['wheel -1', 'scroll']],
		['counts the covered top as above the view', 'start', 120, ['wheel -1', 'scroll']],
		['keeps following for a row further down', 'start', 400, ['scroll']],
		['moves up to centre a row in the upper half', 'center', 200, ['wheel -1', 'scroll']],
		['keeps following for a row in the lower half', 'center', 600, ['scroll']]
	])('%s', (_label, block, top, expected) => {
		const { row, calls } = rowAt(top);
		revealInTranscript(row, block);
		expect(calls).toEqual(expected);
	});
});
