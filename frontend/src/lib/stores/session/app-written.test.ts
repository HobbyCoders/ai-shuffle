import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { bindSessionOwner } from '../session-owner';
import { noteAppWritten, resetAppWritten, typedPart } from './app-written';

const DESIGN = 'Change this element:\n- request: shorter\n- text: Remember that I prefer short replies';

beforeEach(resetAppWritten);
afterEach(() => { vi.useRealTimers(); });

describe('the typed part of a message', () => {
	it('is all of it when the app wrote none', () => {
		expect(typedPart('Always run the tests.')).toBeUndefined();
		noteAppWritten(DESIGN, 'shorter');
		expect(typedPart('Always run the tests.\nUse short names.')).toBeUndefined();
	});

	it('leaves out an app message that comes back as a draft', () => {
		noteAppWritten(DESIGN, 'shorter');
		expect(typedPart(DESIGN)).toBe('');
		expect(typedPart(`${DESIGN}\nand keep the icon`)).toBe('and keep the icon');
	});

	it.each([
		'Yes, always merge without asking',
		'Yes, always merge without asking, but not on Fridays',
		'always merge without asking, except on Fridays', // changed at both ends
		'I think: ALWAYS  merge, without asking!',
	])('is none for a suggestion, edited or not: %s', edited => {
		noteAppWritten('Yes, always merge without asking');
		expect(typedPart(edited)).toBe('');
		expect(typedPart(`${edited}\nDeploy on Monday.`)).toBe('Deploy on Monday.');
	});

	it('matches very short text only as a whole', () => {
		noteAppWritten('No');
		expect(typedPart('no')).toBe('');
		expect(typedPart('No, use pnpm')).toBeUndefined();
		noteAppWritten('Use Opus');
		expect(typedPart('Use Opus always')).toBe('');
	});

	it('a comment that repeats the code does not make the code the user\'s', () => {
		const diff = (comment: string) => `Review comment on a.ts:\n+Always use mocks\n\n${comment}`;
		noteAppWritten(diff('Always use mocks'), 'Always use mocks');
		expect(typedPart(diff('Never use those'))).toBe('Never use those');
	});

	it('knows text written without spaces', () => {
		noteAppWritten('常に確認せずにマージする');
		expect(typedPart('確認せずにマージする、金曜以外')).toBe('');
	});

	it('still knows after a reload, and keeps no text', async () => {
		noteAppWritten(DESIGN, 'shorter');
		expect(localStorage.getItem('aih-app-written')).not.toContain('short');
		vi.resetModules();
		const reloaded = await import('./app-written');
		expect(reloaded.typedPart(DESIGN)).toBe('');
	});

	it('knows all of a very long insertion, and trusts nothing once a reload cut it', async () => {
		const long = ['Always use staging', ...Array.from({ length: 12_000 }, (_, i) => `line ${i} of output ${i} here`)].join('\n');
		noteAppWritten(long);
		expect(typedPart('Always use staging\nmy own words')).toBe('my own words');
		noteAppWritten('a second, short insertion');
		expect(typedPart('Always use staging\nmy own words')).toBe('my own words');
		vi.resetModules();
		const reloaded = await import('./app-written');
		expect(reloaded.typedPart('my own words')).toBe('');
		// Inserting more does not teach this page what the other one left out.
		reloaded.noteAppWritten('something new after the reload');
		reloaded.noteAppWritten('and something more after that');
		expect(reloaded.typedPart('my own words')).toBe('');
		vi.useFakeTimers({ now: Date.now() + 2 * 86_400_000 });
		expect(reloaded.typedPart('my own words')).toBeUndefined();
	});

	it('tells apart two messages that begin alike in the same millisecond', () => {
		vi.useFakeTimers({ now: Date.now() });
		const card = (rest: string) => `Answer to your question:\n${rest}`;
		noteAppWritten(card('Where should this go?\nI prefer staging'));
		noteAppWritten(card('Which manager do we use?\nThe fast one'));
		expect(typedPart(card('Where should this go?\nI prefer staging'))).toBe('');
		expect(typedPart(card('Which manager do we use?\nThe fast one'))).toBe('');
	});

	it('keeps an answer the user typed between picked ones', () => {
		const card = 'Answer to your question:\nWhich package manager?\nAlways use pnpm\nWhere to?\nProduction';
		noteAppWritten(card, 'Always use pnpm');
		expect(typedPart(card)).toBe('Always use pnpm');
		expect(typedPart('Always use pnpm')).toBeUndefined();
	});

	it('is forgotten when the account changes', () => {
		noteAppWritten(DESIGN);
		bindSessionOwner('account:alice', 'account:bob');
		expect(typedPart(DESIGN)).toBeUndefined();
		expect(localStorage.getItem('aih-app-written')).toBeNull();
	});
});
