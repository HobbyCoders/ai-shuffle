/**
 * Which provider accounts have a section on Settings > Usage, and what it
 * shows. The same accounts used to carry a Usage tab (or a Balance group) in
 * their Providers detail.
 */
import { supportsOpenRouterBilling } from '$lib/api/openrouter-billing';
import { supportsXAIBalance } from '$lib/api/provider-balances';
import type { CredentialView, ProviderView } from '../../providers/providers-model';

export type UsageKind = 'claude' | 'subscription' | 'key' | 'antigravity' | 'fal';

export interface UsageAccount {
	provider: ProviderView;
	credential: CredentialView;
	kind: UsageKind;
}

function kindOf(c: CredentialView): UsageKind | null {
	if (c.draft) return null;
	switch (c.flavor) {
		// The plan windows are the CLI's own: only the sign-in Claude Code uses
		// has them, never a saved sign-in that is off.
		case 'cli':
			return !c.subscription || c.subscription.active ? 'claude' : null;
		case 'device':
			return c.row ? 'subscription' : null;
		case 'key':
			return c.row && (supportsOpenRouterBilling(c.row) || supportsXAIBalance(c.row)) ? 'key' : null;
		case 'agy-key':
		case 'agy-business':
		case 'agy-personal':
			return c.row ? 'antigravity' : null;
		case 'fal':
			return 'fal';
		default:
			return null;
	}
}

/** The section heading: a second account of one provider is named, not the provider twice. */
export function usageTitle(provider: Pick<ProviderView, 'name'>, credential: Pick<CredentialView, 'name'>): string {
	return credential.name.startsWith(provider.name) ? credential.name : `${provider.name} · ${credential.name}`;
}

/** Accounts with usage to show, in the Providers order. One Claude section at most. */
export function usageAccounts(views: ProviderView[]): UsageAccount[] {
	const out: UsageAccount[] = [];
	for (const provider of views) {
		if (provider.draft) continue;
		let claudeShown = false;
		for (const credential of provider.credentials) {
			const kind = kindOf(credential);
			if (!kind || (kind === 'claude' && claudeShown)) continue;
			if (kind === 'claude') claudeShown = true;
			out.push({ provider, credential, kind });
		}
	}
	return out;
}
