import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), del: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get, put: mocks.put, post: mocks.post, delete: mocks.del } }));

import { generationChoices } from './generation-choices.svelte';

const PICK = { source: 'fal', account: 'fal-ai', worker: 'worker-a', model: 'fal-ai/flux/dev', options: {} };
const UNKNOWN = { currency: 'USD', unit: 'item', amount: null, total: null, status: 'unknown' };

function reply(quote: Record<string, unknown>) {
	mocks.put.mockImplementation(async (_url: string, body: { choice: object; remember: boolean; origin: string }) => ({
		kind: 'image',
		choice: { ...body.choice, origin: body.origin },
		remembered: body.remember,
		...quote
	}));
}

beforeEach(() => {
	vi.clearAllMocks();
	generationChoices.remembered = {};
	generationChoices.last = {};
});

describe('generationChoices.save', () => {
	it('returns the full save response and keeps the last/remembered semantics', async () => {
		const quote = {
			price: UNKNOWN,
			priced: false,
			quote_error: null,
			unattended_skip_reason: 'stored_choice_unpriced',
			warning: 'This saved choice has no verified price. Unattended runs will skip it until a price is available.'
		};
		reply(quote);
		const saved = await generationChoices.save('image', { ...PICK, origin: 'card' }, false);
		expect(mocks.put).toHaveBeenCalledWith('/generation/choices/image', { choice: PICK, remember: false, origin: 'card' });
		expect(saved).toEqual({ kind: 'image', choice: { ...PICK, origin: 'card' }, remembered: false, ...quote });
		expect(generationChoices.last.image).toEqual({ ...PICK, origin: 'card' });
		expect(generationChoices.remembered.image).toBeUndefined();

		reply({ ...quote, priced: true, unattended_skip_reason: null, warning: null });
		await generationChoices.save('image', PICK, true, 'settings');
		expect(generationChoices.remembered.image).toEqual({ ...PICK, origin: 'settings' });
		expect(generationChoices.last.image).toEqual({ ...PICK, origin: 'settings' });
		// Saving never quotes or submits anything by itself.
		expect(mocks.post).not.toHaveBeenCalled();
	});
});

describe('generationChoices.optionFor', () => {
	const ROW = {
		source: 'fal', account: 'fal-ai', worker: 'worker-b', model: 'fal-ai/kling/v3', kind: 'video' as const, options: {},
		verified: false, price: UNKNOWN, schema: null, available: true, reason: null, status: 'unpriced' as const, name: 'Kling v3'
	};
	const entry = (worker: string) => ({ ...ROW, worker, schema: { fields: [] }, price: { ...UNKNOWN, status: 'estimated', total: '0.7', amount: '0.7' } });

	it('reads a browsed row from the worker that listed it and never takes another worker', async () => {
		mocks.get.mockResolvedValue({ entries: [entry('worker-c'), entry('worker-b')], favourites: {} });
		const option = await generationChoices.optionFor('video', ROW, 'image-to-video');
		expect(option.worker).toBe('worker-b');
		expect(mocks.get.mock.calls[0][0]).toContain('worker=worker-b');
		expect(mocks.get.mock.calls[0][0]).toContain('operation=image-to-video');
		mocks.get.mockResolvedValue({ entries: [entry('worker-c')], favourites: {} });
		await expect(generationChoices.optionFor('video', ROW)).rejects.toThrow('The worker that listed this model no longer offers it.');
	});
});
