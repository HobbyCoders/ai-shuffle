import { afterEach, describe, expect, it, vi } from 'vitest';
import { READER_JUMP_UP, revealInTranscript } from './transcript-reveal';

/** A transcript 100 to 700 on screen, 72px of its top and 24px of its end covered, with a 20px row in it. */
function rowAt(top: number) {
	document.body.innerHTML = '<div role="log" style="scroll-padding-top: 72px; scroll-padding-bottom: 24px"><p></p></div>';
	const log = document.querySelector('div')!, row = document.querySelector('p')!;
	const calls: string[] = [];
	log.getBoundingClientRect = () => ({ top: 100, height: 600, bottom: 700 }) as DOMRect;
	row.getBoundingClientRect = () => ({ top, height: 20 }) as DOMRect;
	log.addEventListener(READER_JUMP_UP, () => calls.push('up'));
	row.scrollIntoView = vi.fn(() => { calls.push('scroll'); });
	return { row, calls };
}

describe('revealInTranscript', () => {
	afterEach(() => { document.body.innerHTML = ''; });

	it.each<[string, ScrollLogicalPosition & ('start' | 'center'), number, string[]]>([
		['tells the transcript first when the row is above the view', 'start', -500, ['up', 'scroll']],
		['counts the covered top as above the view', 'start', 120, ['up', 'scroll']],
		['keeps following for a row further down', 'start', 400, ['scroll']],
		['moves up to centre a row in the upper half', 'center', 200, ['up', 'scroll']],
		['centres in the part that is not covered', 'center', 400, ['up', 'scroll']],
		['keeps following for a row in the lower half', 'center', 600, ['scroll']]
	])('%s', (_label, block, top, expected) => {
		const { row, calls } = rowAt(top);
		revealInTranscript(row, block);
		expect(calls).toEqual(expected);
	});

	it.each([[true, 'auto'], [false, 'smooth']])('while a reply streams (%s) it goes there with behavior %s', (busy, behavior) => {
		const { row } = rowAt(-500);
		row.closest('[role="log"]')!.setAttribute('aria-busy', String(busy));
		revealInTranscript(row, 'start');
		expect(row.scrollIntoView).toHaveBeenCalledExactlyOnceWith({ block: 'start', behavior });
	});
});
