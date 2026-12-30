import { describe, expect, it } from 'vitest';
import { cornerGeometry, placeWords, solidEdge } from './chat-frame.svelte';

describe('the Git pill never covers a message', () => {
	it('needs no room while it fits beside the text column', () => {
		expect(cornerGeometry({ width: 1400, git: true })).toMatchObject({ cornerRoom: 0, tight: false });
	});

	it('gets room in the title and in the edge once it reaches over the column', () => {
		const beside = cornerGeometry({ width: 1400, git: true });
		const over = cornerGeometry({ width: 800, git: true });
		expect(over.cornerRoom).toBeGreaterThan(0);
		expect(over.topRoom).toBeGreaterThan(beside.topRoom);
		expect(over.tight).toBe(false);
		expect(cornerGeometry({ width: 800, git: true, bar: 52 }).topRoom).toBe(over.topRoom + 42);
	});

	it('keeps the small title\'s line under the desktop window\'s header bar too', () => {
		const browser = cornerGeometry({ width: 1400, git: true });
		expect(cornerGeometry({ width: 1400, git: true, bar: 52 }).topRoom).toBe(browser.topRoom + 42);
	});

	it('has the large title gone where the fade over it is solid', () => {
		expect(solidEdge(cornerGeometry({ width: 1400, git: true }))).toBe(40);
		expect(solidEdge(cornerGeometry({ width: 1400, git: true, bar: 52 }))).toBe(82);
		const over = cornerGeometry({ width: 800, git: true, bar: 52 });
		expect(solidEdge(over)).toBe(over.topRoom);
	});

	it('puts the title under it in a narrow chat, and asks for nothing where there is no Git', () => {
		expect(cornerGeometry({ width: 400, git: true }).tight).toBe(true);
		expect(cornerGeometry({ width: 400, git: false })).toMatchObject({ cornerRoom: 0, tight: false });
	});
});

it('says where the chat runs in one line, leaving out what is not known', () => {
	const place = { sessionId: 's', title: 't', project: 'Storefront', branch: 'feat/search', worker: null };
	expect(placeWords(place)).toBe('Storefront, feat/search');
	expect(placeWords({ ...place, branch: null, worker: 'worker-b' })).toBe('Storefront, on worker-b');
	expect(placeWords({ ...place, project: null, branch: null })).toBe('');
});
