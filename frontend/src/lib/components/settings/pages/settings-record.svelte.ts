/**
 * One settings record a page reads and patches whole (usage limits, spending,
 * PR watch, loop guard): the record, load and save errors, forbidden, and a
 * busy flag while a save runs. A failed save shows its error and reloads.
 */
import { getErrorMessage } from '$lib/api/client';
import { isForbidden } from '$lib/settings/access.svelte';
import { LastAnswer } from '$lib/settings/last-answer.svelte';
import { flashSaved } from '$lib/settings/save-status.svelte';
import type { CategoryId } from '$lib/settings/types';

export class SettingsRecord<T, P> {
	value = $state<T | null>(null);
	loadError = $state('');
	forbidden = $state(false);
	saveError = $state('');
	busy = $state(false);
	readonly #get: () => Promise<T>;
	readonly #update: (patch: P) => Promise<T>;
	readonly #what: string;
	readonly #last?: LastAnswer<T>;

	/**
	 * `what` names the record in errors: "Could not read the <what>."
	 * With a `page`, that page opens with the record's last answer.
	 */
	constructor(get: () => Promise<T>, update: (patch: P) => Promise<T>, what: string, page?: CategoryId) {
		if (page) this.#last = new LastAnswer<T>(page, what);
		this.#get = get;
		this.#update = update;
		this.#what = what;
	}

	async load(): Promise<void> {
		this.value ??= this.#last?.open() ?? null;
		try {
			const value = await (this.#last ? this.#last.read(this.#get) : this.#get());
			if (value === undefined) return;
			this.value = value;
			this.loadError = '';
			this.forbidden = false;
		} catch (e) {
			if (isForbidden(e)) this.forbidden = true;
			else this.loadError = getErrorMessage(e, `Could not read the ${this.#what}.`);
		}
	}

	/** Resolves false when the save failed or another save was still running. */
	protected async write(patch: P): Promise<boolean> {
		if (this.busy) return false;
		this.busy = true;
		this.saveError = '';
		try {
			const value = await this.#update(patch);
			this.value = value;
			this.#last?.edited(value);
			flashSaved();
			return true;
		} catch (e) {
			this.saveError = getErrorMessage(e, `Could not save the ${this.#what}.`);
			await this.load();
			return false;
		} finally {
			this.busy = false;
		}
	}
}
