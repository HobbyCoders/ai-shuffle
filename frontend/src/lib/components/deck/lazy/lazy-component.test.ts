import { describe, expect, it, vi } from 'vitest';
import { createLazyComponent } from './lazy-component';

const COMPONENT = { name: 'FakePanel' };

describe('createLazyComponent', () => {
	it('does not import anything until asked', () => {
		const loader = vi.fn(async () => ({ default: COMPONENT }));
		const handle = createLazyComponent('x', loader);
		expect(loader).not.toHaveBeenCalled();
		expect(handle.resolved).toBeNull();
		expect(handle.loading).toBe(false);
	});

	it('resolves the module default and caches it for synchronous reads', async () => {
		const loader = vi.fn(async () => ({ default: COMPONENT }));
		const handle = createLazyComponent('x', loader);

		await expect(handle.load()).resolves.toBe(COMPONENT);
		expect(handle.resolved).toBe(COMPONENT);
		expect(handle.error).toBeNull();

		// A second load is a cache hit, not a second chunk fetch.
		await expect(handle.load()).resolves.toBe(COMPONENT);
		expect(loader).toHaveBeenCalledTimes(1);
	});

	it('dedupes concurrent loads onto one in-flight import', async () => {
		let release: (v: { default: unknown }) => void = () => {};
		const loader = vi.fn(() => new Promise<{ default: unknown }>((res) => (release = res)));
		const handle = createLazyComponent('x', loader);

		const a = handle.load();
		const b = handle.load();
		handle.preload();
		expect(handle.loading).toBe(true);

		release({ default: COMPONENT });
		await expect(a).resolves.toBe(COMPONENT);
		await expect(b).resolves.toBe(COMPONENT);
		expect(loader).toHaveBeenCalledTimes(1);
	});

	it('propagates a chunk-load failure and does NOT cache the rejection', async () => {
		const loader = vi
			.fn()
			.mockRejectedValueOnce(new Error('Failed to fetch dynamically imported module'))
			.mockResolvedValueOnce({ default: COMPONENT });
		const handle = createLazyComponent('x', loader as never);

		await expect(handle.load()).rejects.toThrow(/dynamically imported/);
		expect(handle.error).toBeInstanceOf(Error);
		expect(handle.resolved).toBeNull();
		expect(handle.loading).toBe(false);

		// The retry path must actually re-attempt the import.
		await expect(handle.load()).resolves.toBe(COMPONENT);
		expect(handle.error).toBeNull();
		expect(loader).toHaveBeenCalledTimes(2);
	});
});
