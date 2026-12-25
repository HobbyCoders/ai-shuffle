import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

type CatalogStore = (typeof import('./catalog'))['catalogStore'];

describe('catalogStore.refresh', () => {
	let catalogStore: CatalogStore;
	let fetchMock: ReturnType<typeof vi.fn>;

	beforeEach(async () => {
		vi.resetModules();
		fetchMock = vi.fn();
		vi.stubGlobal('fetch', fetchMock);
		catalogStore = (await import('./catalog')).catalogStore;
	});

	afterEach(() => {
		vi.unstubAllGlobals();
	});

	it('surfaces the server detail when fal.ai cannot be read (502)', async () => {
		const detail = 'Could not refresh the model catalog: fal.ai timed out. Still using the 12 cached models.';
		fetchMock.mockResolvedValueOnce(Response.json(
			{ detail, success: false, error: 'fal.ai timed out', cached_models: 12, categories: [] },
			{ status: 502 },
		));

		await catalogStore.refresh();

		expect(fetchMock).toHaveBeenCalledTimes(1);
		expect(String(fetchMock.mock.calls[0][0])).toContain('/catalog/refresh');
		expect(catalogStore.error).toBe(detail);
		expect(catalogStore.loading).toBe(false);
		expect(catalogStore.loaded).toBe(false);
	});

	it('keeps what a refresh found, and forgets it when the next one fails', async () => {
		const changes = { new: 2, changed: 1, removed: 0 };
		fetchMock
			.mockResolvedValueOnce(Response.json({ success: true, models_fetched: 0, categories: [], changes }))
			.mockResolvedValueOnce(Response.json({ models: [], total: 0 }))
			.mockResolvedValueOnce(Response.json({ detail: 'no' }, { status: 502 }));
		await catalogStore.refresh();
		expect(catalogStore.changes).toEqual(changes);
		await catalogStore.refresh();
		expect(catalogStore.changes).toBeNull();
	});
});

describe('catalogStore.readPrices', () => {
	it('takes in the prices of the rows on screen and how far reading is', async () => {
		vi.resetModules();
		const fetchMock = vi.fn()
			.mockResolvedValueOnce(Response.json({ models: [{ endpoint_id: 'a', price: { total: '1' } }, { endpoint_id: 'b' }], total: 2, catalog_size: 2 }))
			.mockResolvedValueOnce(Response.json({ categories: [], total_models: 2 }))
			.mockResolvedValueOnce(Response.json({ models: { a: { price: null, unavailable: null }, b: { price: { total: '2' }, unavailable: null } }, reading: true, missing: 7 }));
		vi.stubGlobal('fetch', fetchMock);
		const { catalogStore } = await import('./catalog');
		await catalogStore.load();
		await catalogStore.readPrices(['a', 'b']);
		// A price read with the key the owner has since replaced goes.
		expect(catalogStore.getAll().map((m) => m.price?.total ?? null)).toEqual([null, '2']);
		expect(catalogStore.pricing).toEqual({ reading: true, missing: 7 });
		vi.unstubAllGlobals();
	});
});
