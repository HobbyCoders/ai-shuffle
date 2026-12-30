/**
 * Claude Code and Antigravity updates inside a worker's update status
 * (`providers` in GET /settings/application-updates/workers, built by
 * app/core/provider_updates.py). Older peers omit the field.
 *
 * Shared by the sidebar update button and System > Updates; no imports, so
 * the sidebar does not pull in settings state.
 */

export interface ProviderUpdate {
	provider: string;
	name: string;
	installed_version?: string | null;
	latest_version?: string | null;
	/** available: found, not started. failed: tried, and still behind. */
	state: 'available' | 'updating' | 'updated' | 'failed' | string;
	message?: string | null;
}

/** What one provider's row says beside its name. */
export function providerText(item: ProviderUpdate): string {
	if (item.state === 'updating') return 'Updating…';
	if (item.state === 'updated') return 'Updated';
	if (item.state === 'failed') return item.message?.trim() || 'Could not be updated';
	return item.installed_version ? `${item.installed_version} → ${item.latest_version}` : `${item.latest_version} available`;
}

/** Name and state in one phrase. A failure's own message often starts with the name already. */
export function providerLine(item: ProviderUpdate): string {
	const text = providerText(item);
	if (text.startsWith(item.name)) return text;
	return item.state === 'failed' ? `${item.name}: ${text}` : `${item.name} ${text}`;
}

/** Each provider named once: "Claude Code and Antigravity". */
export function providerNames(items: ProviderUpdate[]): string {
	return new Intl.ListFormat('en').format([...new Set(items.map((item) => item.name))]);
}

/** Whether a click would start this one: found, or tried and still behind. */
export const outstanding = (item: ProviderUpdate) => item.state === 'available' || item.state === 'failed';
