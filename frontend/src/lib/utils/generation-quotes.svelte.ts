/**
 * The prices one picker is asking for, shared by the chat card and the
 * automation picker. Quotes are kept by what they price: the model and its
 * exact options. A late answer for another model, or for options since
 * changed, never prices what is on screen, and every answer ends its own
 * wait, whatever is selected by then.
 */
import { getErrorMessage } from '$lib/api/client';
import {
	LatestRequests,
	modelIdentity,
	optionsKey,
	quoteKey,
	type GenerationOption,
	type GenerationPrice
} from './generation-choice';

export interface Quoted {
	price: GenerationPrice | null;
	error: string | null;
}

type Chosen = Record<string, unknown> | undefined;
type Ask = (option: GenerationOption, chosen: Record<string, unknown>) => Promise<{ ok?: boolean; price?: GenerationPrice | null; error?: string | null }>;

const DEBOUNCE_MS = 350;

export class PickerQuotes {
	#quoted = $state<Record<string, Quoted>>({});
	/** Keys whose quote is waiting for the debounce or on its way. */
	#asking = $state<Record<string, true>>({});
	/** The last price quoted for each model, shown (marked busy) while it re-quotes. */
	#shown = $state<Record<string, GenerationPrice>>({});
	// Only the newest request for a key settles it (an older one for the same
	// key, e.g. edit X, Y, back to X, is ignored when it lands).
	#requests = new LatestRequests();
	#timer: ReturnType<typeof setTimeout> | null = null;
	#waiting: string | null = null;
	#ask: Ask;
	#operation: () => string | undefined;
	#landed: (key: string) => void;

	/** `landed` hears of every new price, once it is in place. */
	constructor(ask: Ask, operation: () => string | undefined = () => undefined, landed: (key: string) => void = () => {}) {
		this.#ask = ask;
		this.#operation = operation;
		this.#landed = landed;
	}

	key(option: GenerationOption, chosen: Chosen): string {
		return quoteKey(option, chosen, this.#operation());
	}

	/**
	 * The price of an option as it stands. One that was `offered` with these
	 * options carries its price; anything else (a browsed model, edited
	 * options) is `pending` until exactly it was quoted.
	 */
	at(option: GenerationOption | undefined, chosen: Chosen, offered: boolean): Quoted & { pending: boolean } {
		if (!option) return { price: null, error: null, pending: false };
		const key = this.key(option, chosen);
		const stale = this.#shown[modelIdentity(option, this.#operation())] ?? option.price;
		const done = this.#quoted[key]
			?? (offered && optionsKey(chosen) === optionsKey(option.options) ? { price: option.price, error: null } : null);
		if (!done) return { price: stale, error: null, pending: true };
		return { price: done.error ? stale : done.price, error: done.error, pending: !!this.#asking[key] };
	}

	asking(option: GenerationOption, chosen: Chosen): boolean {
		return !!this.#asking[this.key(option, chosen)];
	}

	/** Quote these options after a short pause; the one still pausing is dropped. */
	schedule(option: GenerationOption, values: Chosen): void {
		const chosen = { ...values };
		const key = this.key(option, chosen);
		this.cancel();
		const token = this.#requests.begin(key);
		this.#asking = { ...this.#asking, [key]: true };
		this.#waiting = key;
		this.#timer = setTimeout(async () => {
			this.#timer = null;
			this.#waiting = null;
			let result: Quoted;
			try {
				const quote = await this.#ask(option, chosen);
				result = quote.ok && quote.price
					? { price: quote.price, error: null }
					: { price: null, error: quote.error || 'These options cannot be priced.' };
			} catch (e) {
				result = { price: null, error: getErrorMessage(e, 'Could not update the price.') };
			}
			// A newer request for this key, a save, or unmount voids this answer.
			if (!this.#requests.settle(key, token)) return;
			this.#unask(key);
			this.#quoted = { ...this.#quoted, [key]: result };
			if (result.price) {
				this.#shown = { ...this.#shown, [modelIdentity(option, this.#operation())]: result.price };
				this.#landed(key);
			}
		}, DEBOUNCE_MS);
	}

	/** Drop the quote still pausing (one on its way still lands, if it is the newest for its key). */
	cancel(): void {
		if (this.#timer) clearTimeout(this.#timer);
		this.#timer = null;
		if (this.#waiting) {
			this.#requests.drop(this.#waiting);
			this.#unask(this.#waiting);
		}
		this.#waiting = null;
	}

	/** Void every outstanding quote (a save starts, the picker closes): none of them may settle anything. */
	void(): void {
		this.cancel();
		this.#requests.reset();
		this.#asking = {};
	}

	/** Forget a failed quote, so it is asked again. */
	retry(option: GenerationOption, chosen: Chosen): void {
		const { [this.key(option, chosen)]: _drop, ...rest } = this.#quoted;
		void _drop;
		this.#quoted = rest;
	}

	#unask(key: string): void {
		const { [key]: _drop, ...rest } = this.#asking;
		void _drop;
		this.#asking = rest;
	}
}
