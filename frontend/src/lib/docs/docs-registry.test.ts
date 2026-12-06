/**
 * R7: the docs markdown is no longer eagerly inlined into the bundle. These
 * tests pin the contract the (unchanged) DocsCard relies on: after
 * `preloadAllDocs()` every synchronous accessor behaves exactly as it did when
 * the glob was eager.
 */
import { describe, expect, it } from 'vitest';
import {
	docs,
	docsLoaded,
	getAllSlugs,
	getDocByFullSlug,
	getDocBySlug,
	getDocsByCategory,
	preloadAllDocs
} from './index';

describe('docs registry', () => {
	it('builds the whole registry on preload, in place', async () => {
		const identity = docs;
		await preloadAllDocs();

		expect(docs).toBe(identity); // stable reference for captured consumers
		expect(docs.length).toBeGreaterThan(10);
		expect(docsLoaded()).toBe(true);
	});

	it('keeps the synchronous lookups working', async () => {
		await preloadAllDocs();
		const first = docs[0];
		expect(getDocBySlug(first.category, first.slug)).toBe(first);
		expect(getDocByFullSlug(`${first.category}/${first.slug}`)).toBe(first);
		expect(getDocsByCategory(first.category)).toContain(first);
		expect(getAllSlugs()).toContain(`${first.category}/${first.slug}`);
		expect(getDocBySlug('nope', 'nope')).toBeUndefined();
	});
});
