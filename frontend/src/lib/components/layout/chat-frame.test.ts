import { describe, expect, it } from 'vitest';
import { cornerGeometry, placeWords } from './chat-frame.svelte';

describe('the Git pill never covers a message', () => {
	it('needs no room while it fits beside the text column', () => {
		expect(cornerGeometry({ width: 1400, pillWidth: 130, pillTop: 14 })).toMatchObject({ cornerRoom: 0, tight: false });
	});

	it('gets room in the title and in the edge once it reaches over the column', () => {
		const beside = cornerGeometry({ width: 1400, pillWidth: 130, pillTop: 14 });
		const over = cornerGeometry({ width: 800, pillWidth: 130, pillTop: 14 });
		expect(over.cornerRoom).toBeGreaterThan(0);
		expect(over.topRoom).toBeGreaterThan(beside.topRoom);
		expect(over.tight).toBe(false);
		expect(cornerGeometry({ width: 800, pillWidth: 130, pillTop: 56 }).topRoom).toBe(over.topRoom + 42);
	});

	it('puts the title under it in a narrow chat, and asks for nothing without a pill', () => {
		expect(cornerGeometry({ width: 400, pillWidth: 130, pillTop: 14 }).tight).toBe(true);
		expect(cornerGeometry({ width: 400, pillWidth: 0, pillTop: 14 })).toMatchObject({ cornerRoom: 0, tight: false });
	});
});

it('says where the chat runs in one line, leaving out what is not known', () => {
	const place = { sessionId: 's', title: 't', project: 'Storefront', branch: 'feat/search', worker: null };
	expect(placeWords(place)).toBe('Storefront, feat/search');
	expect(placeWords({ ...place, branch: null, worker: 'worker-b' })).toBe('Storefront, on worker-b');
	expect(placeWords({ ...place, project: null, branch: null })).toBe('');
});
