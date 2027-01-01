import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import type { GenerationOption } from '$lib/utils/generation-choice';

const mocks = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), del: vi.fn(), send: vi.fn() }));
vi.mock('$lib/api/client', () => ({
	api: { get: mocks.get, put: mocks.put, post: mocks.post, delete: mocks.del },
	getErrorMessage: (e: unknown, fallback: string) => (e instanceof Error ? e.message : fallback)
}));
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	const store = writable({ messages: [] as unknown[], sessionId: 's1' });
	return { activeSession: { subscribe: store.subscribe, sendMessage: mocks.send, reserveSend: () => ({ cancel() {} }), __set: store.set } };
});

import { generationChoices } from '$lib/stores/generation-choices.svelte';
import { refreshWorkerPresence } from '$lib/stores/worker-presence';
import GenerationChoiceCard from './GenerationChoiceCard.svelte';

const PRICE = { currency: 'USD', unit: 'item', amount: '0.025', total: '0.025', status: 'estimated' };
const FAL: GenerationOption = {
	source: 'fal',
	account: 'fal-ai',
	worker: 'worker-a',
	model: 'fal-ai/flux/dev',
	kind: 'image',
	options: { image_size: 'square', num_images: 1 },
	verified: false,
	price: PRICE,
	quick_settings: { image_size: 'square', num_images: 1 },
	schema: {
		fields: [
			{ name: 'prompt', type: 'string', is_primary_text: true },
			{ name: 'image_size', type: 'enum', title: 'Image size', enum: ['square', 'landscape_16_9'], default: 'square' },
			{ name: 'num_images', type: 'integer', title: 'Images', minimum: 1, maximum: 4, default: 1 },
			{ name: 'enable_safety_checker', type: 'boolean', default: true },
			{ name: 'seed', type: 'integer' }
		]
	},
	available: true,
	reason: null,
	label: 'Same as last time'
};
const GROK: GenerationOption = {
	source: 'supergrok',
	account: 'grok-1',
	worker: 'worker-b',
	model: 'grok-imagine-image',
	kind: 'image',
	options: { size: '1k', quality: null, format: 'jpeg' },
	verified: true,
	price: { currency: 'USD', unit: 'item', amount: '0', total: '0', status: 'included' },
	quick_settings: { size: '1k', format: 'jpeg' },
	schema: {
		fields: {
			model: [{ value: 'grok-imagine-image', verified: true, selectable: true }],
			size: [
				{ value: '1k', verified: true, selectable: true },
				{ value: '2k', verified: false, selectable: false, reason: 'not yet verified' }
			],
			format: [{ value: 'jpeg', verified: true, selectable: true }]
		}
	},
	available: true,
	reason: null
};
const OPENAI: GenerationOption = {
	...GROK,
	source: 'openai',
	account: 'api-a',
	model: 'unavailable',
	verified: false,
	price: { currency: 'USD', unit: 'item', amount: null, total: null, status: 'unknown' },
	available: false,
	reason: 'No verified media schema is available for this account.',
	schema: null
};

const UNKNOWN_PRICE_FIXTURE = { currency: 'USD', unit: 'item', amount: null, total: null, status: 'unknown' };

function card(props: Record<string, unknown> = {}) {
	return render(GenerationChoiceCard, {
		props: { kind: 'image', options: [FAL, GROK, OPENAI], tool: 'generateImage', prompt: 'a lighthouse at dusk', toolId: 'tool-1', answeredBy: null, ...props }
	});
}

beforeEach(() => {
	vi.useRealTimers();
	vi.clearAllMocks();
	generationChoices.remembered = {};
	generationChoices.last = {};
	mocks.get.mockResolvedValue({ remembered: {}, last: {}, migrated: true, worker: 'worker-a' });
	mocks.put.mockImplementation(async (_url: string, body: { choice: unknown; origin: string }) => ({ choice: { ...(body.choice as object), origin: body.origin } }));
	mocks.send.mockResolvedValue(true);
	mocks.post.mockImplementation(async (_url: string, body: { choice: { options: Record<string, unknown> } }) => {
		const wide = body.choice.options.image_size === 'landscape_16_9';
		const count = Number(body.choice.options.num_images ?? 1);
		const amount = wide ? 0.04 : 0.025;
		return {
			ok: true,
			priced: true,
			options: body.choice.options,
			price: { ...PRICE, amount: String(amount), total: String(Number((amount * count).toFixed(3))) }
		};
	});
});
afterEach(cleanup);

describe('GenerationChoiceCard', () => {
	it('offers each account with its model, quick settings and price; same as last time first and selected', () => {
		card();
		const radios = screen.getAllByRole('radio');
		expect(radios).toHaveLength(3);
		expect(radios[0].getAttribute('aria-checked')).toBe('true');
		expect(within(radios[0]).getByText('Same as last time')).toBeTruthy();
		expect(within(radios[0]).getByText('Flux Dev')).toBeTruthy();
		expect(within(radios[0]).getByText('$0.025')).toBeTruthy();
		expect(within(radios[0]).getByText(/image size square/)).toBeTruthy();
		expect(within(radios[1]).getByText('Included')).toBeTruthy();
		expect((radios[2] as HTMLButtonElement).disabled).toBe(true);
		expect(within(radios[2]).getByText(/No verified media schema/)).toBeTruthy();
		expect(screen.getByRole('heading', { name: 'How should I make this image?' })).toBeTruthy();
	});

	it('names the worker holding an option that is not on this worker', async () => {
		mocks.get.mockImplementation(async (url: string) =>
			url === '/cluster/installs'
				? { installs: [{ id: 'worker-b', device_id: 'worker-b', device_name: 'DesktopWorker', online: true }], self_instance_id: 'worker-a' }
				: { remembered: {}, last: {}, migrated: true, worker: 'worker-a' }
		);
		await refreshWorkerPresence();
		await generationChoices.load(true);
		const sameOnPeer: GenerationOption = { ...FAL, worker: 'worker-b', label: undefined };
		card({ options: [FAL, sameOnPeer, GROK] });
		const radios = screen.getAllByRole('radio');
		expect(radios[0].querySelector('.gcc-where')).toBeNull();
		await waitFor(() => expect(radios[1].querySelector('.gcc-where')?.textContent).toBe('on DesktopWorker'));
		expect(radios[2].querySelector('.gcc-where')?.textContent).toBe('on DesktopWorker');
	});

	it('lists exactly the selected model’s declared options and re-prices as they change', async () => {
		card();
		await fireEvent.click(screen.getByRole('button', { name: /Advanced/ }));
		expect(screen.getByRole('button', { name: /Advanced/ }).textContent).toContain('4 options for Flux Dev');
		expect(screen.getByLabelText(/Image size/)).toBeTruthy();
		expect(screen.getByLabelText(/^Images/)).toBeTruthy();
		expect(screen.getByLabelText(/Enable safety checker/)).toBeTruthy();
		expect(screen.getByLabelText(/Seed/)).toBeTruthy();
		expect(screen.queryByLabelText(/Prompt/)).toBeNull();
		await fireEvent.change(screen.getByLabelText(/Image size/), { target: { value: 'landscape_16_9' } });
		await fireEvent.input(screen.getByLabelText(/^Images/), { target: { value: '2' } });
		await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1), { timeout: 2000 });
		expect(mocks.post).toHaveBeenCalledWith('/generation/quote', {
			kind: 'image',
			choice: { source: 'fal', account: 'fal-ai', worker: 'worker-a', model: 'fal-ai/flux/dev', options: { image_size: 'landscape_16_9', num_images: 2 } },
			prompt: 'a lighthouse at dusk'
		});
		await waitFor(() => expect(document.querySelector('.gcc-total')?.textContent).toBe('$0.08'));
		expect(screen.getByRole('button', { name: /Advanced/ }).textContent).toContain('2 changed');
	});

	it('steps a decimal range finely enough to keep its default', async () => {
		const fields = [
			{ name: 'guidance_scale', type: 'number', title: 'Guidance', minimum: 1, maximum: 20, default: 3.5 },
			{ name: 'strength', type: 'number', title: 'Strength', minimum: 0, maximum: 1, default: 0.85 },
			{ name: 'steps', type: 'integer', title: 'Steps', minimum: 1, maximum: 50, default: 28 }
		];
		card({ options: [{ ...FAL, options: {}, schema: { fields } }] });
		await fireEvent.click(screen.getByRole('button', { name: /Advanced/ }));
		const step = (label: RegExp) => (screen.getByLabelText(label) as HTMLInputElement).step;
		expect(step(/Guidance/)).toBe('0.1');
		expect(step(/Strength/)).toBe('0.05');
		expect(step(/Steps/)).toBe('1');
		expect((screen.getByLabelText(/Guidance/) as HTMLInputElement).value).toBe('3.5');
	});

	it('shows only verified values for a plan route, locked', async () => {
		card();
		await fireEvent.click(screen.getAllByRole('radio')[1]);
		await fireEvent.click(screen.getByRole('button', { name: /Advanced/ }));
		const size = screen.getByLabelText(/Size/) as HTMLSelectElement;
		expect(size.disabled).toBe(true);
		const options = [...size.options];
		expect(options.find((o) => o.value === '2k')?.disabled).toBe(true);
		expect(options.find((o) => o.value === '2k')?.textContent).toContain('not yet verified');
		expect(screen.queryByLabelText(/^Model/)).toBeNull();
	});

	it('saves the pick as remembered and replies with the exact arguments', async () => {
		card();
		await fireEvent.click(screen.getAllByRole('radio')[1]);
		await fireEvent.click(screen.getByRole('button', { name: 'Use this' }));
		await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
		expect(mocks.put).toHaveBeenCalledWith('/generation/choices/image', {
			choice: { source: 'supergrok', account: 'grok-1', worker: 'worker-b', model: 'grok-imagine-image', options: GROK.options },
			remember: true,
			origin: 'card'
		});
		const message = mocks.send.mock.calls[0][0] as string;
		expect(mocks.send.mock.calls[0][1]).toMatchObject({ ownerWords: '' });
		expect(message).toContain('Use SuperGrok · Grok Imagine Image for this image, included in my plan.');
		expect(message).toContain('"source":"grok-1","model":"grok-imagine-image","worker":"worker-b"');
		await waitFor(() => expect(screen.getByRole('heading', { name: 'Using SuperGrok · Grok Imagine Image' })).toBeTruthy());
		expect(screen.getByText(/remembered for images/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Ask me next time' }));
		expect(mocks.del).toHaveBeenCalledWith('/generation/choices/image');
	});

	it('replies to a native alias card by calling that alias again with the exact pick (#550)', async () => {
		card({ options: [GROK], tool: 'GenerateNativeImage' });
		await fireEvent.click(screen.getByRole('button', { name: 'Use this' }));
		await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
		expect(mocks.put.mock.calls[0][1]).toMatchObject({
			choice: { source: 'supergrok', account: 'grok-1', worker: 'worker-b', model: 'grok-imagine-image', options: GROK.options }
		});
		const message = mocks.send.mock.calls[0][0] as string;
		expect(message).toContain(
			`Call GenerateNativeImage again with the same prompt and ${JSON.stringify({ source: 'grok-1', model: 'grok-imagine-image', worker: 'worker-b', options: GROK.options })}.`
		);
	});

	it('ticks "use this every time" only for an option that costs nothing, until the box is touched', async () => {
		card();
		const box = () => screen.getByRole('checkbox', { name: /Use this every time for images/ }) as HTMLInputElement;
		const radios = screen.getAllByRole('radio');
		expect(box().checked).toBe(false); // fal.ai, priced
		await fireEvent.click(radios[1]);
		expect(box().checked).toBe(true); // SuperGrok, included in the plan
		await fireEvent.click(radios[0]);
		expect(box().checked).toBe(false);
		// Once the user sets it, changing the option keeps their setting.
		await fireEvent.click(box());
		expect(box().checked).toBe(true);
		await fireEvent.click(radios[1]);
		await fireEvent.click(radios[0]);
		expect(box().checked).toBe(true);
	});

	it('keeps an included pick out of memory when the box is unticked', async () => {
		card();
		await fireEvent.click(screen.getAllByRole('radio')[1]);
		await fireEvent.click(screen.getByRole('checkbox', { name: /Use this every time for images/ }));
		await fireEvent.click(screen.getByRole('button', { name: 'Use this' }));
		await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
		expect(mocks.put.mock.calls[0][1]).toMatchObject({ remember: false });
	});

	it('cannot run a choice whose options cannot be priced', async () => {
		mocks.post.mockResolvedValueOnce({ ok: false, error: 'Model options do not match the declared input schema.' });
		card();
		await fireEvent.click(screen.getByRole('button', { name: /Advanced/ }));
		await fireEvent.input(screen.getByLabelText(/Seed/), { target: { value: '7' } });
		expect(await screen.findByText(/do not match the declared input schema/, {}, { timeout: 2000 })).toBeTruthy();
		expect((screen.getByRole('button', { name: 'Use this' }) as HTMLButtonElement).disabled).toBe(true);
	});

	it('lets the owner approve one unbounded fal run, showing why and fal’s raw rate', async () => {
		const unbounded = {
			...UNKNOWN_PRICE_FIXTURE,
			reason: 'billed_by_usage',
			detail: 'fal bills this model by what each run uses, which is not known in advance.',
			rate: { amount: '0.30', unit: 'seconds' }
		};
		mocks.post.mockImplementation(async (_url: string, body: { choice: { options: Record<string, unknown> } }) => ({
			ok: true, priced: false, options: body.choice.options, price: unbounded
		}));
		card({ options: [{ ...FAL, price: unbounded }] });
		const note = await screen.findByTestId('gcc-unbounded');
		expect(note.textContent).toContain('$0.30 per second');
		expect(note.textContent).toContain('not bounded');
		expect(note.textContent).toContain('bills this model by what each run uses');
		expect((screen.getByRole('checkbox', { name: /Use this every time/ }) as HTMLInputElement).disabled).toBe(true);
		const use = screen.getByRole('button', { name: 'Use this' }) as HTMLButtonElement;
		await waitFor(() => expect(use.disabled).toBe(false));
		await fireEvent.click(use);
		await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
		expect(String(mocks.send.mock.calls[0][0])).toContain('no bounded price, $0.30 per second');
		expect(mocks.put.mock.calls[0][1]).toMatchObject({ remember: false });
	});

	it('cannot approve a rate that does not apply to the picked options (4k)', async () => {
		const notListed = {
			...UNKNOWN_PRICE_FIXTURE,
			reason: 'rate_not_listed',
			detail: 'fal lists no token rate for 4k.',
			rate: { amount: '0.0214', unit: '1000 tokens' }
		};
		mocks.post.mockImplementation(async (_url: string, body: { choice: { options: Record<string, unknown> } }) => ({
			ok: true, priced: false, options: body.choice.options, price: notListed
		}));
		card({ options: [{ ...FAL, price: notListed }] });
		expect(await screen.findByText(/fal lists no token rate for 4k\. It cannot run/)).toBeTruthy();
		expect(screen.queryByTestId('gcc-unbounded')).toBeNull();
		expect((screen.getByRole('button', { name: 'Use this' }) as HTMLButtonElement).disabled).toBe(true);
	});

	it('warns before an above-threshold price', () => {
		card({ options: [{ ...FAL, price: { ...PRICE, amount: '0.25', total: '0.25' } }] });
		expect(screen.getByText(/ask again before spending/)).toBeTruthy();
	});

	it('remembers a pick from Settings without replying in a chat', async () => {
		const onsaved = vi.fn();
		card({ variant: 'settings', onsaved, answeredBy: undefined, toolId: '' });
		expect(screen.queryByRole('checkbox')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: /Remember this/ }));
		await waitFor(() => expect(onsaved).toHaveBeenCalledOnce());
		expect(mocks.put.mock.calls[0][1]).toMatchObject({ remember: true, origin: 'settings' });
		expect(mocks.send).not.toHaveBeenCalled();
	});
});

// The save response (#518), with the exact strings app/api/generation_choices.py returns.
const UNKNOWN = { currency: 'USD', unit: 'item', amount: null, total: null, status: 'unknown' };
const SAVED_PRICED = {
	price: { ...PRICE, amount: '0.03', total: '0.03', status: 'quoted' },
	priced: true,
	quote_error: null,
	unattended_skip_reason: null,
	warning: null
};
const SAVED_UNPRICED = {
	price: UNKNOWN,
	priced: false,
	quote_error: null,
	unattended_skip_reason: 'stored_choice_unpriced',
	warning: 'This saved choice has no verified price. Unattended runs will skip it until a price is available.'
};
const unavailable = (error: string) => ({
	price: UNKNOWN,
	priced: false,
	quote_error: error,
	unattended_skip_reason: 'stored_choice_unavailable',
	warning: `${error} Unattended runs will skip it.`
});
const SAVED_UNAVAILABLE = unavailable('This account or model is not available right now.');
const SAVED_TIMEOUT = unavailable("The saved choice's quote timed out. Its worker or provider may be unavailable.");

function saveReplies(quote: Record<string, unknown>) {
	mocks.put.mockImplementation(async (_url: string, body: { choice: object; remember: boolean; origin: string }) => ({
		kind: 'image',
		choice: { ...body.choice, origin: body.origin },
		// The server remembers a pick only once its quote priced it.
		remembered: body.remember && quote.priced === true,
		...quote
	}));
}

const notice = () => document.querySelector('.gcc-saved') as HTMLElement | null;

describe('GenerationChoiceCard save-time quote', () => {
	it('collapses a priced chat pick on the fresh server price, without quoting again', async () => {
		saveReplies(SAVED_PRICED);
		card();
		await fireEvent.click(screen.getByRole('button', { name: 'Use this' }));
		await waitFor(() => expect(screen.getByRole('heading', { name: 'Using fal.ai · Flux Dev' })).toBeTruthy());
		// The card priced it at $0.025; the server's fresh quote is what it shows now.
		expect(document.querySelector('.gcc-sub')?.textContent).toContain('$0.03');
		expect(document.querySelector('.gcc-sub-warn')).toBeNull();
		expect(mocks.post).not.toHaveBeenCalled();
		expect(mocks.send).toHaveBeenCalledOnce();
	});

	it('keeps an unpriced chat pick open with the server warning, and on the collapsed line', async () => {
		saveReplies(SAVED_UNPRICED);
		card();
		await fireEvent.click(screen.getAllByRole('radio')[1]);
		await fireEvent.click(screen.getByRole('button', { name: 'Use this' }));
		const alert = await screen.findByRole('alert');
		expect(alert.textContent).toContain('Saved as your last choice:');
		expect(alert.textContent).toContain('SuperGrok · Grok Imagine Image');
		expect(alert.textContent).toContain('No verified price');
		expect(alert.textContent).toContain(SAVED_UNPRICED.warning);
		expect(within(alert).getByText('Unknown')).toBeTruthy();
		expect(notice()?.dataset.state).toBe('unpriced');
		// Still expanded: the pick went out once, nothing was quoted or resent.
		expect(screen.getAllByRole('radio')).toHaveLength(3);
		expect(mocks.send).toHaveBeenCalledOnce();
		expect(mocks.post).not.toHaveBeenCalled();
		expect(generationChoices.remembered.image).toBeUndefined();
		await fireEvent.click(screen.getByRole('button', { name: 'Hide' }));
		expect(screen.getByRole('heading', { name: 'Using SuperGrok · Grok Imagine Image' })).toBeTruthy();
		expect(document.querySelector('.gcc-sub')?.textContent).toContain('Unknown');
		expect(document.querySelector('.gcc-sub-warn')?.textContent).toContain('Unattended runs will skip it');
	});

	it.each([
		['an unavailable route', SAVED_UNAVAILABLE],
		['a 2-second quote timeout', SAVED_TIMEOUT],
		['another quote failure', unavailable('A fresh quote for this saved choice is unavailable right now.')]
	])('keeps the pick and names %s as unavailable, not unpriced', async (_name, quote) => {
		saveReplies(quote);
		card();
		await fireEvent.click(screen.getByRole('button', { name: 'Use this' }));
		const alert = await screen.findByRole('alert');
		expect(notice()?.dataset.state).toBe('unavailable');
		expect(alert.textContent).toContain('Unavailable now');
		expect(alert.textContent).toContain(quote.quote_error);
		expect(alert.textContent).toContain('Unattended runs will skip it.');
		expect(alert.textContent).not.toContain('No verified price');
		expect(within(alert).getByText('No quote')).toBeTruthy();
		expect(generationChoices.last.image?.model).toBe('fal-ai/flux/dev');
		expect(mocks.post).not.toHaveBeenCalled();
	});

	it('still shows what was saved when the chat reply then fails to send', async () => {
		saveReplies(SAVED_UNPRICED);
		mocks.send.mockResolvedValue(false);
		card();
		await fireEvent.click(screen.getByRole('button', { name: 'Use this' }));
		await waitFor(() => expect(screen.getByText(/Your pick was saved, but the reply could not be sent/)).toBeTruthy());
		expect(notice()?.textContent).toContain(SAVED_UNPRICED.warning);
		expect(notice()?.textContent).toContain('Saved as your last choice:');
		expect(generationChoices.last.image?.model).toBe('fal-ai/flux/dev');
		// Not answered: the card stays open and can be used again.
		expect(screen.queryByRole('button', { name: 'Hide' })).toBeNull();
		expect((screen.getByRole('button', { name: 'Use this' }) as HTMLButtonElement).disabled).toBe(false);
	});
});

describe('GenerationChoiceCard: provider, then any model, then its options', () => {
	const RECRAFT: GenerationOption = {
		...FAL,
		model: 'fal-ai/recraft/v3',
		label: undefined,
		options: { style: 'realistic' },
		quick_settings: { style: 'realistic' },
		price: { ...PRICE, amount: '0.04', total: '0.04' },
		schema: { fields: [{ name: 'prompt', type: 'string', is_primary_text: true }, { name: 'style', type: 'enum', title: 'Style', enum: ['realistic', 'vector'], default: 'realistic' }] }
	};
	const UNQUOTED = { ...UNKNOWN_PRICE_FIXTURE, reason: 'not_quoted', detail: 'Pick this model to price its options.', rate: { amount: '0.04', unit: 'images' } };
	const row = (model: string, name: string, extra: Record<string, unknown> = {}) => ({
		source: 'fal', account: 'fal-ai', worker: 'worker-a', model, kind: 'image', options: {}, verified: false,
		price: UNQUOTED, schema: null, available: true, reason: null, status: 'unpriced', name, ...extra
	});

	beforeEach(() => {
		mocks.get.mockImplementation(async (url: string) => {
			if (url.startsWith('/generation/choices')) return { remembered: {}, last: {}, migrated: true, worker: 'worker-a' };
			if (url.startsWith('/generation/providers/image')) {
				return {
					kind: 'image', operation: 'text-to-image', operation_label: 'Text to image',
					providers: [
						{ source: 'fal', account: 'fal-ai', workers: ['worker-a'], available: true, reason: null, native: false, model_count: 3 },
						{ source: 'supergrok', account: 'grok-9', workers: ['worker-c'], available: false, reason: 'Update that worker.', native: true }
					]
				};
			}
			if (url.startsWith('/generation/models/image')) {
				const q = new URLSearchParams(url.split('?')[1]);
				if (q.get('query') === 'nothing') return { models: [], total: 0, offset: 0, limit: 20, has_more: false };
				if (q.get('offset') === '2') return { models: [row('fal-ai/sdxl', 'SDXL', { available: false, reason: 'fal is down.' , status: 'unavailable'})], total: 3, offset: 2, limit: 20, has_more: false };
				return { models: [row('fal-ai/recraft/v3', 'Recraft V3'), row('fal-ai/flux/dev', 'FLUX dev')], total: 3, offset: 0, limit: 20, has_more: true };
			}
			if (url.startsWith('/generation/catalog')) return { entries: [{ ...RECRAFT, status: 'available' }], favourites: {}, kinds: ['image'], limit: 1 };
			throw new Error(`unexpected ${url}`);
		});
	});

	it('lists providers with unavailable reasons, pages and searches on the server, and never shows unknown as free', async () => {
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		const providers = await screen.findByRole('radiogroup', { name: 'Provider' });
		expect(within(providers).getByRole('radio', { name: /fal\.ai/ }).getAttribute('aria-checked')).toBe('true');
		expect(screen.getByText(/Update that worker\./)).toBeTruthy();
		const recraft = await screen.findByRole('button', { name: /Recraft V3/ });
		expect(recraft.textContent).toContain('$0.04 per image');
		expect(recraft.textContent).not.toMatch(/Free|Included/);
		expect(screen.getByText('2 of 3')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
		const sdxl = await screen.findByRole<HTMLButtonElement>('button', { name: /SDXL/ });
		expect(sdxl.getAttribute('aria-disabled')).toBe('true');
		expect(within(sdxl).getByText('fal is down.')).toBeTruthy();
		expect(mocks.get).toHaveBeenCalledWith(expect.stringMatching(/\/generation\/models\/image\?source=fal&offset=2&limit=20/));
		await fireEvent.input(screen.getByPlaceholderText('Search 3 models'), { target: { value: 'nothing' } });
		expect(await screen.findByText('No model matches “nothing”.')).toBeTruthy();
		expect(mocks.get).toHaveBeenCalledWith(expect.stringContaining('query=nothing'));
	});

	it('labels a truly unpriced row Unknown with its reason, apart from rows only waiting for a quote', async () => {
		const listing = mocks.get.getMockImplementation()!;
		const odd = { ...UNKNOWN_PRICE_FIXTURE, reason: 'unit_unknown', detail: 'fal bills this in units it does not explain.', rate: { amount: '0.014', unit: 'units' } };
		mocks.get.mockImplementation(async (url: string) =>
			url.startsWith('/generation/models/image')
				? { models: [row('fal-ai/recraft/v3', 'Recraft V3'), row('fal-ai/odd', 'Odd Model', { price: odd })], total: 2, offset: 0, limit: 20, has_more: false }
				: listing(url)
		);
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		const oddRow = await screen.findByRole('button', { name: /Odd Model/ });
		expect(oddRow.textContent).toContain('Unknown');
		expect(oddRow.getAttribute('title')).toBe('fal bills this in units it does not explain.');
		const recraft = screen.getByRole('button', { name: /Recraft V3/ });
		expect(recraft.textContent).not.toContain('Unknown');
		expect(recraft.textContent).toContain('$0.04 per image');
	});

	it('says in full why a listed model cannot be used, on a row the keyboard reaches', async () => {
		const reason = 'This model needs image_url and mask_url, which generateImage does not send. It can be run with runFalModel.';
		withModels([row('fal-ai/inpaint', 'Inpaint', { available: false, reason, status: 'unavailable' })], () => RECRAFT);
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		const refused = await screen.findByRole('button', { name: new RegExp(`Inpaint.*${reason}`) }) as HTMLButtonElement;
		expect(refused.getAttribute('aria-disabled')).toBe('true');
		refused.focus();
		expect(document.activeElement).toBe(refused);
		const asked = mocks.get.mock.calls.length;
		await fireEvent.click(refused);
		expect(mocks.get.mock.calls.length).toBe(asked);
		expect(screen.queryByRole('radio', { name: /Picked/ })).toBeNull();
	});

	it('checks a model browsed in Settings against the operation it was listed for, and keeps an unfit one out', async () => {
		const listing = mocks.get.getMockImplementation()!;
		const reason = 'This model needs image_url, mask_url, which generateImage does not send.';
		mocks.get.mockImplementation(async (url: string) =>
			url.startsWith('/generation/catalog')
				? { entries: [{ ...RECRAFT, available: false, reason, status: 'unavailable' }], favourites: {}, kinds: ['image'], limit: 1 }
				: listing(url)
		);
		card({ variant: 'settings', answeredBy: undefined, toolId: '' });
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Recraft V3/ }));
		expect(await screen.findByText(reason, { exact: false })).toBeTruthy();
		expect(mocks.get).toHaveBeenCalledWith(expect.stringMatching(/^\/generation\/catalog\?.*operation=text-to-image/));
		expect(screen.queryByRole('radio', { name: /Picked/ })).toBeNull();
	});

	// ── Round-1 review: quotes belong to a model and its exact options ──

	const ODD = {
		...RECRAFT, model: 'fal-ai/odd', name: 'Odd Model',
		price: { ...UNKNOWN_PRICE_FIXTURE, reason: 'unsupported_unit', detail: 'fal bills this per video segment.', rate: { amount: '0.05', unit: 'video segments' } }
	};
	const odd = { ...UNKNOWN_PRICE_FIXTURE, reason: 'unsupported_unit', detail: 'fal bills this per video segment.', rate: { amount: '0.05', unit: 'video segments' } };
	function withModels(models: unknown[], catalog: (model: string, url: string) => unknown) {
		const listing = mocks.get.getMockImplementation()!;
		mocks.get.mockImplementation(async (url: string) => {
			if (url.startsWith('/generation/models/image')) return { models, total: models.length, offset: 0, limit: 20, has_more: false };
			if (url.startsWith('/generation/catalog')) {
				const model = new URLSearchParams(url.split('?')[1]).get('model')!;
				return { entries: [await catalog(model, url)], favourites: {}, kinds: ['image'], limit: 1 };
			}
			return listing(url);
		});
	}
	type Held = { resolve: (v: unknown) => void; reject: (e: unknown) => void };
	const useButton = () => screen.getByRole('button', { name: /^Use / }) as HTMLButtonElement;

	it('never lets a late quote for one browsed model price the model picked after it', async () => {
		withModels([row('fal-ai/recraft/v3', 'Recraft V3'), row('fal-ai/odd', 'Odd Model', { price: odd })],
			(model) => ({ ...(model === 'fal-ai/odd' ? ODD : RECRAFT), status: 'available' }));
		let release: (v: unknown) => void = () => {};
		mocks.post.mockImplementation(async (_url: string, body: { choice: { model: string; options: Record<string, unknown> } }) => {
			if (body.choice.model === 'fal-ai/odd') return { ok: true, priced: false, price: odd };
			if (body.choice.options.style === 'vector') return new Promise((resolve) => (release = resolve));
			return { ok: true, priced: true, price: { ...PRICE, amount: '0.04', total: '0.04' } };
		});
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Recraft V3/ }));
		await fireEvent.change(await screen.findByLabelText('Style'), { target: { value: 'vector' } });
		await waitFor(() => expect(mocks.post).toHaveBeenCalledWith('/generation/quote', expect.objectContaining({ choice: expect.objectContaining({ options: { style: 'vector' } }) })));
		await fireEvent.click(screen.getByRole('button', { name: /Odd Model/ }));
		await waitFor(() => expect(screen.getByRole('radio', { name: /Picked/ }).textContent).toMatch(/odd/i));
		release({ ok: true, priced: true, price: { ...PRICE, amount: '0.08', total: '0.08' } });
		await new Promise((r) => setTimeout(r, 20));
		expect(screen.getByRole('radio', { name: /Picked/ }).textContent).toMatch(/Unknown/);
		expect(useButton().disabled).toBe(true);
	});

	it('never runs the model selected before while the picked one is loading or refused', async () => {
		const refused = { ...RECRAFT, available: false, reason: 'This model needs voice, which generateImage does not send.', status: 'unavailable' };
		let answer: (v: unknown) => void = () => {};
		withModels([row('fal-ai/recraft/v3', 'Recraft V3'), row('fal-ai/odd', 'Odd Model')],
			(model) => (model === 'fal-ai/odd' ? new Promise((_, fail) => (answer = fail)) : refused));
		card();
		expect(useButton().disabled).toBe(false);
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		// Still loading, also with the browser closed: the earlier model stays unusable.
		void fireEvent.click(await screen.findByRole('button', { name: /Odd Model/ }));
		await fireEvent.click(useButton());
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		expect(useButton().disabled).toBe(true);
		// The lookup failed.
		answer(new Error('That worker is offline.'));
		expect(await screen.findByText(/Odd Model: That worker is offline\./)).toBeTruthy();
		expect(useButton().disabled).toBe(true);
		// The tool cannot run it.
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Recraft V3/ }));
		expect(await screen.findByText(/Recraft V3: This model needs voice/)).toBeTruthy();
		await fireEvent.click(useButton());
		expect(useButton().disabled).toBe(true);
		expect(screen.queryAllByRole('radio', { checked: true }).map((r) => r.textContent).filter((t) => /flux/i.test(t ?? ''))).toEqual([]);
		expect(mocks.put).not.toHaveBeenCalled();
		// Choosing a suggestion again is a new pick.
		await fireEvent.click(screen.getByRole('radio', { name: /Same as last time/ }));
		expect(screen.queryByText(/This model needs voice/)).toBeNull();
		expect(useButton().disabled).toBe(false);
	});

	// S23: every way a quote can end, after its model lost the selection to a refused one.
	it.each([
		['a price', (q: Held) => q.resolve({ ok: true, priced: true, price: { ...PRICE, amount: '0.04', total: '0.04' } }), true],
		['a refusal', (q: Held) => q.resolve({ ok: false, error: 'These options cannot be priced.' }), false],
		['an error', (q: Held) => q.reject(new Error('That worker is offline.')), false],
		['an abort', (q: Held) => q.reject(new DOMException('The operation was aborted.', 'AbortError')), false]
	] as const)('a quote that ends in %s after a refused pick leaves its model selectable', async (_name, end, usable) => {
		const refused = { ...RECRAFT, model: 'fal-ai/odd', available: false, reason: 'This model needs voice.', status: 'unavailable' };
		withModels([row('fal-ai/recraft/v3', 'Recraft V3'), row('fal-ai/odd', 'Odd Model')],
			(model) => (model === 'fal-ai/odd' ? refused : { ...RECRAFT, status: 'available' }));
		const held: Held[] = [];
		mocks.post.mockImplementation(() => new Promise((resolve, reject) => held.push({ resolve, reject })));
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Recraft V3/ }));
		await waitFor(() => expect(held.length).toBe(1));
		await fireEvent.click(screen.getByRole('button', { name: /Odd Model/ }));
		expect(await screen.findByText(/Odd Model: This model needs voice\./)).toBeTruthy();
		end(held[0]);
		await new Promise((r) => setTimeout(r, 20));
		expect(useButton().disabled).toBe(true);
		await fireEvent.click(screen.getByRole('radio', { name: /Picked/ }));
		if (usable) await waitFor(() => expect(useButton().disabled).toBe(false));
		else {
			// It says why and can be asked again; it does not wait for ever.
			await fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
			await waitFor(() => expect(held.length).toBe(2));
			held[1].resolve({ ok: true, priced: true, price: { ...PRICE, amount: '0.04', total: '0.04' } });
			await waitFor(() => expect(useButton().disabled).toBe(false));
		}
	});

	it('asks for the inputs a model needs before it prices or runs it', async () => {
		withModels([row('fal-ai/recraft/v3', 'Recraft V3')], () => ({
			...RECRAFT, status: 'available', needs: ['voice', 'strength', 'speaker'], price: UNKNOWN_PRICE_FIXTURE,
			schema: { fields: [...(RECRAFT.schema!.fields as object[]), { name: 'voice', type: 'string', title: 'Voice' },
				{ name: 'strength', type: 'number', title: 'Strength', minimum: 0, maximum: 2 },
				{ name: 'speaker', type: 'object', title: 'Speaker', enum: [{ name: 'Max' }, { name: 'Cleo' }] }] }
		}));
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Recraft V3/ }));
		expect(await screen.findByText(/Fill in Voice, Strength, Speaker/)).toBeTruthy();
		const speaker = screen.getByLabelText(/Speaker/) as HTMLSelectElement;
		expect([...speaker.options].map((o) => o.text.trim())).toEqual(['Choose one', 'Max', 'Cleo']);
		await fireEvent.change(speaker, { target: { value: speaker.options[2].value } });
		await fireEvent.input(screen.getByLabelText(/Voice/), { target: { value: 'Alice' } });
		expect(screen.getByText(/Fill in Strength/)).toBeTruthy();
		expect(useButton().disabled).toBe(true);
		expect(mocks.post).not.toHaveBeenCalled();
		let release: (v: unknown) => void = () => {};
		mocks.post.mockImplementationOnce(() => new Promise((resolve) => (release = resolve)));
		await fireEvent.input(screen.getByLabelText(/Strength/), { target: { value: '0' } });
		// Not "cannot run": its price is only on its way.
		expect(screen.getByText('Checking the price…')).toBeTruthy();
		expect(screen.queryByText(/cannot run/)).toBeNull();
		await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
		expect(screen.queryByText(/cannot run/)).toBeNull();
		release({ ok: true, priced: true, price: PRICE });
		await waitFor(() => expect(useButton().disabled).toBe(false));
		await fireEvent.click(useButton());
		await waitFor(() => expect(mocks.put).toHaveBeenCalled());
		expect(mocks.put.mock.calls[0][1].choice).toMatchObject({ model: 'fal-ai/recraft/v3', options: { voice: 'Alice', strength: 0, speaker: { name: 'Cleo' } } });
	});

	it('quotes a browsed model with this prompt before it can be used, even with no options to edit', async () => {
		const NEEDS = { ...UNKNOWN_PRICE_FIXTURE, reason: 'needs_prompt', detail: 'fal bills this per character of the prompt.', rate: { amount: '0.0001', unit: 'characters' } };
		const TTS = { ...RECRAFT, model: 'fal-ai/tts', options: {}, quick_settings: {}, price: NEEDS, schema: { fields: [{ name: 'text', type: 'string', is_primary_text: true }] } };
		withModels([row('fal-ai/tts', 'Speech', { price: NEEDS })], () => ({ ...TTS, status: 'unpriced' }));
		let release: (v: unknown) => void = () => {};
		mocks.post.mockImplementation(() => new Promise((resolve) => (release = resolve)));
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Speech/ }));
		await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
		expect(mocks.post).toHaveBeenCalledWith('/generation/quote', expect.objectContaining({
			prompt: 'a lighthouse at dusk', choice: expect.objectContaining({ model: 'fal-ai/tts', worker: 'worker-a' })
		}));
		expect(useButton().disabled).toBe(true);
		release({ ok: true, priced: true, price: { ...PRICE, amount: '0.002', total: '0.002' } });
		await waitFor(() => expect(useButton().disabled).toBe(false));
		expect(screen.getByRole('radio', { name: /Picked/ }).textContent).toContain('$0.002');
		expect(mocks.post).toHaveBeenCalledTimes(1);
	});

	it('loads a browsed model only from the worker that listed it, never another worker', async () => {
		withModels([row('fal-ai/recraft/v3', 'Recraft V3')], () => ({ ...RECRAFT, worker: 'worker-c', status: 'available' }));
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Recraft V3/ }));
		expect(await screen.findByText(/The worker that listed this model no longer offers it\./)).toBeTruthy();
		expect(mocks.get).toHaveBeenCalledWith(expect.stringMatching(/\/generation\/catalog\?.*worker=worker-a/));
		expect(screen.queryByRole('radio', { name: /Picked/ })).toBeNull();
	});

	it('runs a native provider’s model picked from All models with its exact account, worker and model', async () => {
		const listing = mocks.get.getMockImplementation()!;
		const PRO = { ...GROK, model: 'grok-imagine-image-pro', options: { size: '1k' }, name: 'Grok Imagine Pro', status: 'available' };
		mocks.get.mockImplementation(async (url: string) => {
			if (url.startsWith('/generation/providers/image')) {
				return {
					kind: 'image', operation: 'text-to-image', operation_label: 'Text to image',
					providers: [
						{ source: 'fal', account: 'fal-ai', workers: ['worker-a'], available: true, reason: null, native: false, model_count: 3 },
						{ source: 'supergrok', account: 'grok-1', workers: ['worker-b'], available: true, reason: null, native: true }
					]
				};
			}
			if (url.includes('source=grok-1')) return { models: [PRO], total: 1, offset: 0, limit: 20, has_more: false };
			return listing(url);
		});
		mocks.post.mockImplementation(async (_url: string, body: { choice: { options: Record<string, unknown> } }) => ({
			ok: true, priced: true, options: body.choice.options, price: GROK.price
		}));
		card({ options: [FAL] });
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(within(await screen.findByRole('radiogroup', { name: 'Provider' })).getByRole('radio', { name: /SuperGrok/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Grok Imagine Pro/ }));
		await waitFor(() => expect(mocks.post).toHaveBeenCalledWith('/generation/quote', expect.objectContaining({
			choice: expect.objectContaining({ source: 'supergrok', account: 'grok-1', worker: 'worker-b', model: 'grok-imagine-image-pro' }),
			prompt: 'a lighthouse at dusk'
		})));
		// A native row needs no detail read: it is listed with its options.
		expect(mocks.get).not.toHaveBeenCalledWith(expect.stringContaining('/generation/catalog'));
		const use = screen.getByRole('button', { name: 'Use this' }) as HTMLButtonElement;
		await waitFor(() => expect(use.disabled).toBe(false));
		await fireEvent.click(use);
		await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
		expect(mocks.put.mock.calls[0][1]).toMatchObject({
			choice: { source: 'supergrok', account: 'grok-1', worker: 'worker-b', model: 'grok-imagine-image-pro', options: { size: '1k' } }
		});
		expect(mocks.send.mock.calls[0][0]).toContain(
			`Call generateImage again with the same prompt and ${JSON.stringify({ source: 'grok-1', model: 'grok-imagine-image-pro', worker: 'worker-b', options: { size: '1k' } })}.`
		);
	});

	it('marks the picked row by account, worker and model, and reopens on the pick’s worker', async () => {
		const listing = mocks.get.getMockImplementation()!;
		let bGone = false;
		const fal = (worker: string, name: string) =>
			({ source: 'fal', account: 'fal-ai', worker, worker_name: name, workers: [worker], available: true, reason: null, native: false, model_count: 1 });
		mocks.get.mockImplementation(async (url: string) => {
			const q = new URLSearchParams(url.split('?')[1] ?? '');
			if (url.startsWith('/generation/providers/image')) {
				return { kind: 'image', operation: 'text-to-image', operation_label: 'Text to image',
					providers: bGone ? [fal('worker-a', 'This device')] : [fal('worker-a', 'This device'), fal('worker-b', 'Box-b')] };
			}
			if (url.startsWith('/generation/models/image')) {
				const worker = q.get('worker')!;
				return { models: [row('fal-ai/same', 'Same Model', { worker })], total: 1, offset: 0, limit: 20, has_more: false, worker, available: true };
			}
			if (url.startsWith('/generation/catalog')) {
				return { entries: [{ ...RECRAFT, model: q.get('model'), worker: q.get('worker'), status: 'available' }], favourites: {}, kinds: ['image'], limit: 1 };
			}
			return listing(url);
		});
		mocks.post.mockImplementation(async () => ({ ok: true, priced: true, price: { ...PRICE, amount: '0.04', total: '0.04' } }));
		card();
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		const providers = await screen.findByRole('radiogroup', { name: 'Provider' });
		await fireEvent.click(within(providers).getByRole('radio', { name: /fal\.ai · Box-b/ }));
		await fireEvent.click(await screen.findByRole('button', { name: /Same Model/ }));
		await waitFor(() => expect(screen.getByRole('button', { name: /Same Model/ }).getAttribute('aria-pressed')).toBe('true'));
		// The same endpoint on another worker is not the pick.
		await fireEvent.click(within(providers).getByRole('radio', { name: /fal\.ai · This device/ }));
		await waitFor(() => expect(mocks.get).toHaveBeenLastCalledWith(expect.stringMatching(/worker=worker-a/)));
		await waitFor(() => expect(screen.getByRole('button', { name: /Same Model/ }).getAttribute('aria-pressed')).toBe('false'));
		// Reopened, the browser starts on the pick's worker.
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		const again = await screen.findByRole('radiogroup', { name: 'Provider' });
		await waitFor(() => expect(within(again).getByRole('radio', { name: /fal\.ai · Box-b/ }).getAttribute('aria-checked')).toBe('true'));
		// That worker gone, the pick is kept and the browser says where it lives.
		bGone = true;
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		await fireEvent.click(screen.getByRole('button', { name: /All models/ }));
		// The worker's label comes from presence (other tests in this file name worker-b).
		expect((await screen.findByText(/holds the current pick and is not serving fal\.ai models right now\. The pick is kept\./)).textContent).toMatch(/^\s*(worker-b|DesktopWorker) holds/);
		expect(screen.getByRole('radio', { name: /Picked/ }).textContent).toMatch(/same/i);
	});
});
