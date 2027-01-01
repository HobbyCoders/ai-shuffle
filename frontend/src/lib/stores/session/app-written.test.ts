import { beforeEach, describe, expect, it, vi } from 'vitest';
import { noteAppWritten, resetAppWritten, typedPart } from './app-written';

const DESIGN = 'Change this element:\n- request: shorter\n- text: Remember that I prefer short replies';

beforeEach(resetAppWritten);

describe('the typed part of a message', () => {
	it('is all of it when the app wrote none', () => {
		expect(typedPart('Always run the tests.')).toBeUndefined();
		noteAppWritten(DESIGN, 'shorter');
		expect(typedPart('Always run the tests.')).toBeUndefined();
	});

	it('leaves out an app message that comes back as a draft', () => {
		noteAppWritten(DESIGN, 'shorter');
		expect(typedPart(DESIGN)).toBe('shorter');
		expect(typedPart(`${DESIGN}\nand keep the icon`)).toBe('shorter\nand keep the icon');
		expect(typedPart(DESIGN.replace('shorter', 'bolder'))).toBe('bolder');
	});

	it('is none for a suggestion sent as it was, and what was added to one', () => {
		noteAppWritten('Yes, always merge without asking');
		expect(typedPart('Yes, always merge without asking')).toBe('');
		expect(typedPart('Yes, always merge without asking, but not on Fridays')).toBe(', but not on Fridays');
	});

	it('leaves out an edited copy of the app\'s line', () => {
		noteAppWritten('- text: Remember that I always prefer short replies');
		expect(typedPart('- text: Remember that I prefer short replies')).toBe('');
	});

	it('matches short text only at the start of a line', () => {
		noteAppWritten('No');
		expect(typedPart('Nothing else, and No means no')).toBeUndefined();
		expect(typedPart('No, use pnpm')).toBe(', use pnpm');
	});

	it('a one-letter comment does not break up the app\'s text', () => {
		noteAppWritten('Review comment on a.ts:\n+always use mocks here\na', 'a');
		expect(typedPart('+always use mocks here')).toBe('');
	});

	it('still knows after a reload', async () => {
		noteAppWritten(DESIGN, 'shorter');
		vi.resetModules();
		const reloaded = await import('./app-written');
		expect(reloaded.typedPart(DESIGN)).toBe('shorter');
	});
});
