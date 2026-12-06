/**
 * Which provider accounts have a section on Settings > Usage, and what it
 * shows. The same accounts used to carry a Usage tab (or a Balance group) in
 * their Providers detail.
 */
import { supportsOpenRouterBilling } from '$lib/api/openrouter-billing';
import { supportsXAIBalance } from '$lib/api/provider-balances';
import type { CredentialView, ProviderView } from '../../providers/providers-model';
import { safeKeyHint } from '../../providers/credential-display';

export type UsageKind = 'claude' | 'subscription' | 'key' | 'antigravity' | 'fal';

export interface UsageAccount {
	provider: ProviderView;
	credential: CredentialView;
	kind: UsageKind;
	/** Section heading, unique on the page. */
	title: string;
	/** Email or key hint under the heading, when known. */
	identity: string | null;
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

/**
 * Which account this is, as Providers shows it: the sign-in's email, or the
 * key's masked hint. Two same-plan sign-ins share a name, and spending a
 * banked reset on the wrong one can't be undone.
 */
export function usageIdentity(credential: CredentialView): string | null {
	const row = credential.row;
	const email = (row?.account_email ?? credential.subscription?.email ?? '').trim();
	if (email) return email;
	return row ? safeKeyHint(row.auth_token_masked) || null : null;
}

/**
 * The one Claude sign-in whose section shows the plan windows: the active
 * saved sign-in, else the CLI's own. During recovery Providers lists a
 * default row ahead of the selected saved one; the saved one wins, so its
 * pane's Usage link lands on the section.
 */
export function claudeUsageCredential(provider: Pick<ProviderView, 'credentials'>): CredentialView | null {
	const cli = provider.credentials.filter((c) => kindOf(c) === 'claude');
	return cli.find((c) => c.subscription?.active) ?? cli[0] ?? null;
}

/** Accounts with usage to show, in the Providers order. One Claude section at most. */
export function usageAccounts(views: ProviderView[]): UsageAccount[] {
	const out: UsageAccount[] = [];
	const seen = new Map<string, number>();
	for (const provider of views) {
		if (provider.draft) continue;
		const claude = claudeUsageCredential(provider);
		for (const credential of provider.credentials) {
			const kind = kindOf(credential);
			if (!kind || (kind === 'claude' && credential !== claude)) continue;
			const identity = usageIdentity(credential);
			let title = usageTitle(provider, credential);
			// Nothing tells them apart (no email, no key hint): number the later ones.
			const key = `${title}\u0000${identity ?? ''}`;
			const n = (seen.get(key) ?? 0) + 1;
			seen.set(key, n);
			if (n > 1) title = `${title} (${n})`;
			out.push({ provider, credential, kind, title, identity });
		}
	}
	return out;
}

/** "Name · email" for a search breadcrumb or a confirm. */
export function usageLabel(account: Pick<UsageAccount, 'title' | 'identity'>): string {
	return account.identity ? `${account.title} · ${account.identity}` : account.title;
}
