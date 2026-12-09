/**
 * One settings record a page reads and patches whole (usage limits, spending,
 * PR watch, loop guard): the record, load and save errors, forbidden, and a
 * busy flag while a save runs. A failed save shows its error and reloads.
 */
import { getErrorMessage } from '$lib/api/client';
import { isForbidden } from '$lib/settings/access.svelte';
import { flashSaved } from '$lib/settings/save-status.svelte';

export class SettingsRecord<T, P> {
	value = $state<T | null>(null);
	loadError = $state('');
	forbidden = $state(false);
	saveError = $state('');
	busy = $state(false);
	readonly #get: () => Promise<T>;
	readonly #update: (patch: P) => Promise<T>;
	readonly #what: string;

	/** `what` names the record in errors: "Could not read the <what>." */
	constructor(get: () => Promise<T>, update: (patch: P) => Promise<T>, what: string) {
		this.#get = get;
		this.#update = update;
		this.#what = what;
	}

	async load(): Promise<void> {
		try {
			this.value = await this.#get();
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
			this.value = await this.#update(patch);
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
