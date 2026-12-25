/**
 * Generation choice card: reading a unified generation tool result and
 * turning a pick into the reply the agent acts on.
 *
 * `generateImage` / `generateVideo` / `generateAudio` / `textTo3D` return
 * `status: "choose"` when nothing was named and nothing is remembered
 * (app/core/generation_resolver.py). The chat renders that result as a card.
 */
import type { ChatMessage } from '$lib/stores/types';
import { displayToolName } from './tool-icons';
import { stripUntrustedFence } from './untrusted-fence';

export type GenerationKind = 'image' | 'video' | 'audio' | '3d';

export const GENERATION_TOOLS: Record<string, GenerationKind> = {
	generateImage: 'image',
	generateVideo: 'video',
	generateAudio: 'audio',
	textTo3D: '3d'
};

export const KIND_LABEL: Record<GenerationKind, { noun: string; plural: string }> = {
	image: { noun: 'image', plural: 'images' },
	video: { noun: 'video', plural: 'videos' },
	audio: { noun: 'audio clip', plural: 'audio' },
	'3d': { noun: '3D model', plural: '3D models' }
};

/** Same threshold as the resolver: above it the agent asks before spending. */
export const CONFIRM_ABOVE_USD = 0.1;

export interface GenerationPrice {
	currency: string;
	unit: string;
	amount: string | null;
	total: string | null;
	status: 'estimated' | 'quoted' | 'included' | 'reported' | 'unknown' | string;
	/** Unknown only: machine-readable cause (app/services/fal_pricing.py REASONS). */
	reason?: string;
	/** Unknown only: a short sentence saying why. */
	detail?: string;
	/** Unknown only: fal's raw rate, when it lists one. */
	rate?: { amount: string; unit: string };
	/** Unknown only: what one run cost on average, in USD. Informs; never a price. */
	typical?: string;
	/** Unknown only: the part fal could price, so the least a run costs. */
	at_least?: string;
	/** Estimated: the assumptions behind the figure (e.g. "length up to 30 s"). */
	basis?: string;
}

/** fal schema field (app/services/fal_schema.py ParamField). */
export interface SchemaField {
	name: string;
	type: string;
	title?: string;
	description?: string;
	required?: boolean;
	default?: unknown;
	enum?: unknown[] | null;
	minimum?: number | null;
	maximum?: number | null;
	is_file?: boolean;
	is_primary_text?: boolean;
}

/** A native capability value (app/core/native_generation_settings.py). */
export interface NativeValue {
	value: unknown;
	verified: boolean;
	selectable: boolean;
	reason?: string;
}

export interface GenerationOption {
	source: string;
	account: string;
	worker: string;
	model: string;
	kind: GenerationKind;
	options: Record<string, unknown>;
	verified: boolean;
	price: GenerationPrice;
	quick_settings?: Record<string, unknown>;
	schema?: { fields?: SchemaField[] | Record<string, NativeValue[]>; [key: string]: unknown } | null;
	available: boolean;
	reason?: string | null;
	label?: string;
	/** Inputs without a default that the call does not send: the card asks for them first. */
	needs?: string[];
}

export interface GenerationChoice {
	source?: string;
	account?: string;
	worker?: string;
	model: string;
	options: Record<string, unknown>;
	origin?: string;
}

/**
 * One row of the all-account catalog (`GET /generation/catalog`): a source on
 * the worker that holds the account, with its verification, live price and
 * whether it can run. `unpriced` rows are refused at run time like
 * `unavailable` ones; only `available` can generate.
 */
export type CatalogStatus = 'available' | 'unpriced' | 'unavailable';

export interface CatalogEntry extends GenerationOption {
	status: CatalogStatus;
}

/** A provider or account that can make one kind for one operation (`GET /generation/providers/{kind}`). */
export interface GenerationProvider {
	source: string;
	account: string;
	workers: string[];
	available: boolean;
	reason: string | null;
	native: boolean;
	/** A subscription account's model. */
	model?: string;
	/** fal: how many models fit the operation. */
	model_count?: number;
	/** fal: the one worker whose catalog this row browses (one row per keyed worker). */
	worker?: string | null;
	worker_name?: string | null;
}

export interface ProvidersResponse {
	kind: GenerationKind;
	operation: string;
	operation_label: string;
	providers: GenerationProvider[];
}

/** One row of a provider's models (`GET /generation/models/{kind}`). */
export interface ModelRow extends CatalogEntry {
	/** fal's display name and category. */
	name?: string;
	category?: string;
	description?: string;
}

export interface ModelPage {
	models: ModelRow[];
	total: number;
	offset: number;
	limit: number;
	has_more: boolean;
	/** The worker that served this fal page (the one asked for). */
	worker?: string | null;
	/** Why that worker cannot answer now (offline, needs an update). */
	notice?: string | null;
	/** False when the worker could not answer: keep what is shown, offer a reload. */
	available?: boolean;
}

/** One provider row: a subscription account, or fal on one worker. */
export function providerKey(provider: Pick<GenerationProvider, 'source' | 'account' | 'worker'>): string {
	return provider.source === 'fal' ? `fal:${provider.worker ?? ''}` : provider.account;
}

/** A fal row names its worker only when more than one worker lists fal. */
export function providerTitle(provider: GenerationProvider, all: readonly GenerationProvider[]): string {
	const base = sourceLabel(provider.source);
	if (provider.source !== 'fal' || !provider.worker_name) return base;
	return all.filter((p) => p.source === 'fal').length > 1 ? `${base} · ${provider.worker_name}` : base;
}

/** A model row's title: fal's display name, else the readable model id. */
export function modelRowTitle(row: Pick<ModelRow, 'name' | 'model'>): string {
	return row.name?.trim() || modelLabel(row.model);
}

/**
 * A short name for the worker holding an account: its device name when the
 * install registry knows it, `This worker` for the local one, else a clipped
 * id. `self` is the local worker's device id.
 */
export function workerLabel(
	worker: string | undefined,
	installs: readonly { id: string; device_id?: string; device_name: string; is_self?: boolean }[] | null,
	self: string
): string {
	if (!worker) return 'Unknown worker';
	const install = installs?.find((i) => i.device_id === worker || i.id === worker);
	if (install?.device_name) return install.device_name;
	if (worker === self || worker === 'local') return 'This worker';
	return worker.length > 14 ? `${worker.slice(0, 12)}…` : worker;
}

export interface ChooseResult {
	kind: GenerationKind;
	tool: string;
	options: GenerationOption[];
	prompt: string;
	/** What the call does (`image-to-video`...); the model browser lists models that fit it. */
	operation?: string;
	rememberedUnavailable: boolean;
	/** The remembered choice has no known price, so it did not run unasked. */
	rememberedUnpriced: boolean;
}

export interface RememberedResult {
	kind: GenerationKind;
	choice: GenerationChoice;
	price: GenerationPrice | null;
}

/**
 * Guarded compatibility aliases (#545 / #550): the native harness registers
 * them bare, and they return the same choose / needs-confirmation /
 * remembered envelopes as the unified tools. No MCP server serves them, so
 * any prefixed name carrying one is a third-party tool, never ours.
 */
export const NATIVE_GENERATION_ALIASES: Record<string, GenerationKind> = {
	GenerateNativeImage: 'image',
	GenerateNativeVideo: 'video'
};

/** The unified generation tool a row called, or null for any other tool. */
export function generationToolKind(toolName: string | undefined): GenerationKind | null {
	if (!toolName) return null;
	if (Object.hasOwn(NATIVE_GENERATION_ALIASES, toolName)) return NATIVE_GENERATION_ALIASES[toolName];
	const bare = displayToolName(toolName);
	const kind = GENERATION_TOOLS[bare];
	if (!kind) return null;
	// Bare names (native loop) or the bundled ai-tools server only; a user MCP
	// server that happens to name a tool `generateImage` is not ours.
	if (bare === toolName || /(^|__)ai-tools__/.test(toolName)) return kind;
	return null;
}

function parseResult(text: string | undefined): Record<string, unknown> | null {
	const raw = stripUntrustedFence(text)?.trim();
	if (!raw || raw[0] !== '{') return null;
	try {
		const value = JSON.parse(raw);
		return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
	} catch {
		return null;
	}
}

function isOption(value: unknown): value is GenerationOption {
	if (!value || typeof value !== 'object') return false;
	const o = value as Record<string, unknown>;
	return (
		typeof o.source === 'string' &&
		typeof o.account === 'string' &&
		typeof o.worker === 'string' &&
		typeof o.model === 'string' &&
		!!o.price &&
		typeof o.price === 'object'
	);
}

/** A `choose` result on a unified generation tool row, else null. */
export function chooseResult(message: Pick<ChatMessage, 'type' | 'toolName' | 'toolResult' | 'toolInput'>): ChooseResult | null {
	if (message.type !== 'tool_use') return null;
	const kind = generationToolKind(message.toolName);
	if (!kind) return null;
	const result = parseResult(message.toolResult);
	if (!result || result.status !== 'choose' || !Array.isArray(result.options)) return null;
	const options = result.options.filter(isOption).map((o) => ({
		...o,
		kind,
		options: o.options && typeof o.options === 'object' ? o.options : {},
		available: o.available !== false
	}));
	if (!options.length) return null;
	const prompt = typeof message.toolInput?.prompt === 'string' ? message.toolInput.prompt : '';
	return {
		kind,
		tool: displayToolName(message.toolName!),
		options,
		prompt,
		...(typeof result.operation === 'string' && /^[a-z0-9-]{1,40}$/.test(result.operation) ? { operation: result.operation } : {}),
		rememberedUnavailable: result.remembered_unavailable === true,
		rememberedUnpriced: result.remembered_unpriced === true
	};
}

/** A completed/failed/confirmation result that ran the remembered choice. */
export function rememberedResult(message: Pick<ChatMessage, 'type' | 'toolName' | 'toolResult'>): RememberedResult | null {
	if (message.type !== 'tool_use') return null;
	const kind = generationToolKind(message.toolName);
	if (!kind) return null;
	const result = parseResult(message.toolResult);
	if (!result || result.remembered !== true) return null;
	const choice = result.choice as GenerationChoice | undefined;
	if (!choice || typeof choice.model !== 'string') return null;
	return { kind, choice, price: (result.price as GenerationPrice) ?? null };
}

/**
 * A tool row the transcript keeps on screen after the turn settles: a choice
 * card asks the reader to decide, and a run that spent on the remembered
 * choice without asking keeps its "Ask me next time / Change" line in view.
 */
export function isGenerationChoiceRow(message: ChatMessage): boolean {
	return chooseResult(message) !== null || rememberedResult(message) !== null;
}

// ── Labels ─────────────────────────────────────────────────────────────

const SOURCE_LABEL: Record<string, string> = {
	fal: 'fal.ai',
	chatgpt: 'ChatGPT plan',
	supergrok: 'SuperGrok',
	openai: 'OpenAI API',
	xai: 'xAI API'
};

export function sourceLabel(source: string | undefined): string {
	if (!source) return 'Saved account';
	return SOURCE_LABEL[source] ?? source;
}

/** `fal-ai/flux/dev` → `Flux Dev`; native `default` → `Plan default`. */
export function modelLabel(model: string): string {
	if (!model) return 'Model';
	if (model === 'default') return 'Plan default';
	const tail = model.includes('/') ? model.split('/').filter(Boolean).slice(1).join(' ') || model : model;
	return tail
		.replace(/[-_]+/g, ' ')
		.replace(/\s+/g, ' ')
		.trim()
		.replace(/\b([a-z])/g, (c) => c.toUpperCase())
		.replace(/\b[A-Z][a-z0-9]*\b/g, (word) => ACRONYMS.get(word.toLowerCase()) ?? word);
}

/** Words a title-cased model id would get wrong (`Gpt Image 2` → `GPT Image 2`). */
const ACRONYMS = new Map(['gpt', 'hd', 'sd', 'sdxl', 'ai', 'xai', 'tts', 'ltx', 'v2v', 'i2v', 't2v', '3d'].map((w) => [w, w.toUpperCase()]));

function money(value: string | null): number | null {
	if (value === null || value === undefined) return null;
	const n = Number(value);
	return Number.isFinite(n) ? n : null;
}

export function formatUsd(n: number): string {
	if (n === 0) return '$0';
	if (n > 0 && n < 0.0001) return 'under $0.0001';
	if (n < 0.01) return `$${n.toFixed(4).replace(/0+$/, '')}`;
	if (n < 1) return `$${n.toFixed(3).replace(/0$/, '')}`;
	return `$${n.toFixed(2)}`;
}

export interface PriceView {
	/** Big figure: `$0.025`, `Included`, `usually ~$0.003`, `Unknown`. */
	figure: string;
	/** Small print: `per image`, `for this run`, `in your plan`, `3 × $0.02`. */
	note: string;
	/** Can run (a known price); unknown prices are refused by the resolver. */
	priced: boolean;
	/** Above the confirmation threshold: the agent asks before spending. */
	asksFirst: boolean;
	total: number | null;
	/** Why the price is unknown, or the assumptions behind an estimate. */
	detail?: string;
	/** Unknown price with fal's raw rate, e.g. `$0.30 per second`. */
	rate?: string;
	/** Unknown price: what a run usually costs, e.g. `about $0.0033 per run`. */
	usual?: string;
	/** Unknown quantity at a rate that applies: the owner may approve one run. */
	approvable?: boolean;
}

/** generation_resolver.UNPRICED_APPROVABLE_REASONS: the rate applies, only the quantity is unknown. */
const APPROVABLE_REASONS = new Set(['billed_by_usage', 'depends_on_input', 'needs_option', 'length_not_declared']);

/** fal's raw rate in words: `$0.30 per second`, `$0.0214 per 1000 tokens`. */
export function rateText(rate: GenerationPrice['rate']): string | undefined {
	if (!rate || money(rate.amount) === null) return undefined;
	const unit = (rate.unit || '').trim() || 'unit';
	return `$${rate.amount} per ${/^[a-z]+s$/.test(unit) ? unit.slice(0, -1) : unit}`;
}

/** `kind` names the priced thing (`per image`); without one it is a run. */
export function priceView(price: GenerationPrice | null | undefined, kind?: GenerationKind): PriceView {
	const noun = kind ? KIND_LABEL[kind].noun : 'run';
	if (!price || price.currency !== 'USD') return { figure: 'Unknown', note: 'price unavailable', priced: false, asksFirst: false, total: null };
	if (price.status === 'included') return { figure: 'Included', note: 'in your plan', priced: true, asksFirst: false, total: 0 };
	const amount = money(price.amount);
	const total = money(price.total);
	if (amount === null || total === null || price.status === 'unknown') {
		const rate = rateText(price.rate);
		const typical = money(price.typical ?? null);
		const least = money(price.at_least ?? null);
		const known = typical ? `usually ~${formatUsd(typical)}` : least ? `at least ${formatUsd(least)}` : null;
		return {
			figure: known ?? 'Unknown',
			note: known ? 'per run, can be more' : (rate ?? 'price unavailable'),
			priced: false,
			asksFirst: false,
			total: null,
			...(price.detail ? { detail: price.detail } : {}),
			...(rate ? { rate } : {}),
			...(typical ? { usual: `about ${formatUsd(typical)} per run` } : {}),
			// A unit we cannot read may still be approved where fal says what a run usually costs.
			...(rate && (APPROVABLE_REASONS.has(price.reason ?? '') || (price.reason === 'unsupported_unit' && typical))
				? { approvable: true }
				: {})
		};
	}
	const count = amount > 0 ? Math.round(total / amount) : 1;
	// fal's own estimate is for everything the request makes, not for each item.
	const each = price.unit === 'run' ? 'for this run' : `per ${noun}`;
	const note = count > 1 ? `${count} × ${formatUsd(amount)}` : `${each}${price.status === 'estimated' ? ', estimated' : ''}`;
	return {
		figure: formatUsd(total),
		note,
		priced: true,
		asksFirst: Math.max(total, amount) > CONFIRM_ABOVE_USD,
		total,
		...(price.basis ? { detail: `Based on ${price.basis}.` } : {})
	};
}

// ── Save-time quote (#518 / #542) ─────────────────────────────────────

/** Why unattended runs will skip a just-saved pick (app/api/generation_choices.py). */
export type UnattendedSkipReason = 'stored_choice_unavailable' | 'stored_choice_unpriced';

/**
 * The fresh server-side quote a save reports: `PUT /generation/choices/{kind}`
 * and `PUT /generation/jobs/{id}/choices/{kind}`. `priced` means unattended
 * runs can use the pick; otherwise `warning` says why they will skip it. The
 * pick is stored either way, and nothing was submitted or approved.
 */
export interface SaveQuote {
	price: GenerationPrice;
	priced: boolean;
	quote_error: string | null;
	unattended_skip_reason: UnattendedSkipReason | null;
	warning: string | null;
}

export interface SaveOutcome {
	/** `priced`: unattended runs can use it. `unpriced`: no verified price. `unavailable`: route or quote failed. */
	state: 'priced' | 'unpriced' | 'unavailable';
	/** Short label for the state, never colour alone. */
	tag: string;
	/** The fresh server price (`$0.04`, `Included`), or why there is none. */
	figure: string;
	note: string;
	/** The server's sentence about unattended runs; null when they can use it. */
	warning: string | null;
}

/**
 * How to present a save response. Null when the response carries no quote
 * (a staged draft, or a server older than #518): say nothing rather than guess.
 */
export function saveOutcome(result: Partial<SaveQuote> | null | undefined, kind: GenerationKind): SaveOutcome | null {
	if (!result || typeof result.priced !== 'boolean') return null;
	if (result.priced) {
		const view = priceView(result.price, kind);
		return { state: 'priced', tag: 'Priced', figure: view.figure, note: view.note, warning: null };
	}
	if (result.unattended_skip_reason === 'stored_choice_unavailable') {
		return {
			state: 'unavailable',
			tag: 'Unavailable now',
			figure: 'No quote',
			note: 'could not be priced',
			warning: result.warning || `${result.quote_error || 'This saved choice is unavailable right now.'} Unattended runs will skip it.`
		};
	}
	return {
		state: 'unpriced',
		tag: 'No verified price',
		figure: 'Unknown',
		note: 'price unavailable',
		warning: result.warning || 'This saved choice has no verified price. Unattended runs will skip it until a price is available.'
	};
}

/** The quote a save reported, in the shape `POST /generation/quote` returns. */
export function quoteFromSave(result: Partial<SaveQuote>): { ok: boolean; price?: GenerationPrice; priced?: boolean; error?: string } | null {
	if (typeof result.priced !== 'boolean') return null;
	if (result.unattended_skip_reason === 'stored_choice_unavailable') {
		return { ok: false, error: result.quote_error || 'This choice is not available right now.' };
	}
	return { ok: true, price: result.price, priced: result.priced };
}

export function formatValue(value: unknown): string {
	if (value === null || value === undefined || value === '') return 'default';
	if (typeof value === 'boolean') return value ? 'on' : 'off';
	if (typeof value === 'object') return JSON.stringify(value);
	return String(value);
}

/** One of a field's declared choices as a select's value and label; a choice wrapped in an object (`{name: "Max"}`) reads as "Max". */
export const choiceValue = (choice: unknown): string => (choice && typeof choice === 'object' ? JSON.stringify(choice) : String(choice ?? ''));
export const choiceLabel = (choice: unknown): string => (choice && typeof choice === 'object' ? Object.values(choice).join(' ') : String(choice));

/** Up to `max` short `name value` chips for the quick settings line. */
export function quickChips(option: Pick<GenerationOption, 'quick_settings' | 'options'>, max = 3): string[] {
	const source = option.quick_settings && Object.keys(option.quick_settings).length ? option.quick_settings : option.options;
	return Object.entries(source ?? {})
		.filter(([, v]) => v !== null && v !== undefined && typeof v !== 'object')
		.slice(0, max)
		.map(([k, v]) => `${k.replace(/_/g, ' ')} ${formatValue(v)}`);
}

/**
 * The chips an option shows for the options it will run with (`values`):
 * edited settings first, then the server's quick settings, so a card never
 * shows the defaults next to a price quoted for edited options.
 */
export function optionChips(option: Pick<GenerationOption, 'quick_settings' | 'options'>, values: Record<string, unknown>, max = 3): string[] {
	const quick = option.quick_settings && Object.keys(option.quick_settings).length ? Object.keys(option.quick_settings) : Object.keys(values);
	const edited = Object.keys(values).filter((k) => JSON.stringify(values[k]) !== JSON.stringify(option.options?.[k]));
	const shown = [...edited, ...quick.filter((k) => !edited.includes(k))].filter((k) => Object.hasOwn(values, k));
	return quickChips({ options: Object.fromEntries(shown.map((k) => [k, values[k]])) }, max);
}

export function choiceOf(option: GenerationOption, options: Record<string, unknown> = option.options): GenerationChoice {
	return { source: option.source, account: option.account, worker: option.worker, model: option.model, options };
}

function canonical(value: unknown): unknown {
	if (Array.isArray(value)) return value.map(canonical);
	if (value && typeof value === 'object') {
		const out: Record<string, unknown> = {};
		for (const k of Object.keys(value).sort()) {
			const v = (value as Record<string, unknown>)[k];
			if (v !== undefined) out[k] = canonical(v);
		}
		return out;
	}
	return value;
}

/** The options as JSON exactly as sent on the wire, keys sorted at every depth. */
export function optionsKey(options: Record<string, unknown> | undefined): string {
	return JSON.stringify(canonical(options ?? {}));
}

/**
 * Per-key request tokens, shared by the chat card and the automation picker:
 * only the latest request for a key may settle it, so an older answer for the
 * same key (edit X, Y, back to X) never ends the wait for the newer one.
 * `reset()` voids every outstanding request (close, save, destroy).
 */
export class LatestRequests {
	private latest = new Map<string, number>();
	private next = 0;

	/** Start a request for `key`; pass the token to `settle`. */
	begin(key: string): number {
		const token = ++this.next;
		this.latest.set(key, token);
		return token;
	}

	/** True once, for the newest request of `key`; false for any stale answer. */
	settle(key: string, token: number): boolean {
		if (this.latest.get(key) !== token) return false;
		this.latest.delete(key);
		return true;
	}

	pending(key: string): boolean {
		return this.latest.has(key);
	}

	/** Forget `key`'s outstanding request: its answer will be ignored. */
	drop(key: string): void {
		this.latest.delete(key);
	}

	reset(): void {
		this.latest.clear();
	}
}

/** Which model a quote is for: source, account, holding worker, model and operation. */
export function modelIdentity(option: Pick<GenerationOption, 'source' | 'account' | 'worker' | 'model'>, operation?: string): string {
	return JSON.stringify([option.source, option.account, option.worker ?? null, option.model, operation ?? null]);
}

/**
 * The key a quote is kept under: the model and its exact options. A quote
 * answers only for its key, so a late answer for another model, or for
 * options since changed, never prices what is on screen.
 */
export function quoteKey(
	option: Pick<GenerationOption, 'source' | 'account' | 'worker' | 'model'>,
	options: Record<string, unknown> | undefined,
	operation?: string
): string {
	return modelIdentity(option, operation) + optionsKey(options);
}

export function sameChoice(a: Partial<GenerationChoice> | null | undefined, b: Partial<GenerationChoice> | null | undefined): boolean {
	if (!a || !b) return false;
	return (['source', 'account', 'worker', 'model'] as const).every((k) => !a[k] || !b[k] || a[k] === b[k]) && a.model === b.model;
}

/** The price figure a `pickMessage` reply names (`$0.08`, `Included`), or null. */
export function repliedFigure(reply: string): string | null {
	const firstLine = reply.split('\n', 1)[0];
	if (/^Use .+ for this .+, included in my plan\./.test(firstLine)) return 'Included';
	return firstLine.match(/^Use .+ for this .+? \((\$\d+(?:\.\d+)?)\)\./)?.[1] ?? null;
}

/**
 * The user's reply: a plain sentence they can read, with the exact arguments
 * the agent passes back (the resolver needs account, model, worker, options).
 */
export function pickMessage(tool: string, kind: GenerationKind, option: GenerationOption, options: Record<string, unknown>, price: PriceView, remember: boolean): string {
	const label = `${sourceLabel(option.source)} · ${modelLabel(option.model)}`;
	const cost = price.priced
		? price.figure === 'Included' ? ', included in my plan' : ` (${price.figure})`
		: price.approvable ? ` (no bounded price, ${price.rate}; ask me to approve it)` : '';
	const args = JSON.stringify({ source: option.account, model: option.model, worker: option.worker, options });
	const memory = remember ? ` I saved it as my choice for ${KIND_LABEL[kind].plural}.` : '';
	return `Use ${label} for this ${KIND_LABEL[kind].noun}${cost}.${memory}\nCall ${tool} again with the same prompt and ${args}.`;
}
