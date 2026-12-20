import { gitSettings, type GitChange, type GitSettings } from '$lib/api/auth';
import { getErrorMessage } from '$lib/api/client';
import { isForbidden } from '$lib/settings/access.svelte';

export class GitSettingsFlow {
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
		try {
			const result = await gitSettings(change);
			this.settings = result;
			// A server change must not overwrite an unsaved identity edit.
			if (!change || change.action === 'identity' || change.action === 'reset') {
				this.name = result.name;
				this.email = result.email;
			}
		} catch (e) {
			if (isForbidden(e)) this.forbidden = true;
			else this.error = getErrorMessage(e, 'Could not access Git settings.');
		} finally {
			this.busy = false;
		}
	}
}
