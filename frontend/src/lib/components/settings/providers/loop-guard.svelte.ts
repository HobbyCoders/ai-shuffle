/**
 * The subscription loop guard, as the Claude subscription's Policy and Usage
 * tabs show it: a budget for unattended Claude turns (automations, wake-ups,
 * background workers, connectors) while Claude runs on the subscription, a
 * time limit for background workers, and the turns it holds for the owner.
 * It does nothing on a cloud provider or gateway, while Claude is off, or for
 * runs on a Claude · API model.
 */
import { getErrorMessage } from '$lib/api/client';
import {
	confirmHeldTurn,
	dismissHeldTurn,
	getLoopGuard,
	updateLoopGuard,
	type LoopGuardSettings,
	type LoopGuardStatus
} from '$lib/api/loop-guard';
import { SettingsRecord } from '../pages/settings-record.svelte';

export const HELD_SOURCE_LABELS: Record<string, string> = {
	automation: 'Automation',
	wakeup: 'Scheduled wake-up',
	provider_agent: 'Background worker',
	connector: 'Connector'
};

export class LoopGuard extends SettingsRecord<LoopGuardStatus, Partial<LoopGuardSettings>> {
	constructor() {
		super(() => getLoopGuard(), (patch) => updateLoopGuard(patch), 'loop guard settings');
	}

	get status(): LoopGuardStatus | null {
		return this.value;
	}

	async save(patch: Partial<LoopGuardSettings>): Promise<void> {
		await this.write(patch);
	}

	async act(id: string, action: 'confirm' | 'dismiss'): Promise<void> {
		if (this.busy) return;
		this.busy = true;
		this.saveError = '';
		try {
			if (action === 'confirm') await confirmHeldTurn(id);
			else await dismissHeldTurn(id);
		} catch (e) {
			this.saveError = getErrorMessage(e, 'Could not update the held turn.');
		} finally {
			this.busy = false;
			await this.load();
		}
	}
}

/** "Scheduled wake-up, 14:02". */
export function heldTitle(source: string, heldAt: number): string {
	const time = new Date(heldAt * 1000).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
	return `${HELD_SOURCE_LABELS[source] ?? source}, ${time}`;
}

/** The first five words of a held prompt, for the row hint. */
export function promptHint(prompt: string | null): string | undefined {
	const words = (prompt ?? '').trim().split(/\s+/).filter(Boolean);
	if (!words.length) return undefined;
	return words.slice(0, 5).join(' ') + (words.length > 5 ? '…' : '');
}
