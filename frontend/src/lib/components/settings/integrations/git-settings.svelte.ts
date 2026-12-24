import { gitSettings, type GitChange, type GitSettings } from '$lib/api/auth';
import { getErrorMessage } from '$lib/api/client';
import { isForbidden } from '$lib/settings/access.svelte';
import { LastAnswer } from '$lib/settings/last-answer.svelte';

export class GitSettingsFlow {
	#last = new LastAnswer<GitSettings>('integrations', 'git');
	settings = $state<GitSettings | null>(null);
	busy = $state(false);
	forbidden = $state(false);
	error = $state('');
	name = $state('');
	email = $state('');

	summary = $derived(this.settings?.version
		? this.settings.server || this.settings.name || 'Installed'
		: this.settings ? 'Not installed' : this.error ? 'Status unknown' : 'Checking');

	async run(change?: GitChange) {
		if (this.busy) return;
		this.busy = true;
		this.error = '';
		if (!change && !this.settings) this.#show(this.#last.open(), true);
		try {
			const result = change ? await gitSettings(change) : await this.#last.read(() => gitSettings());
			if (change) this.#last.edited(result);
			// A server change must not overwrite an unsaved identity edit.
			this.#show(result, !change || change.action === 'identity' || change.action === 'reset');
		} catch (e) {
			if (isForbidden(e)) this.forbidden = true;
			else this.error = getErrorMessage(e, 'Could not access Git settings.');
		} finally {
			this.busy = false;
		}
	}

	#show(result: GitSettings | undefined, identity: boolean) {
		if (!result) return;
		this.settings = result;
		if (!identity) return;
		this.name = result.name;
		this.email = result.email;
	}
}
