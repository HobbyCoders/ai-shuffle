import { describe, expect, it } from 'vitest';
import {
	ANTIGRAVITY_GUARD_KEY,
	antigravityGuarded,
	buildProviders,
	type ProvidersInput
} from './providers-model';
import { claudeSummary, row } from './fixtures';

const agy = (auth_mode: string, extra_env: Record<string, string> = {}) =>
	row({
		id: `agy-${auth_mode}`,
		name: '',
		provider_type: 'antigravity',
		auth_mode,
		base_url: '',
		auth_token_set: auth_mode === 'gemini-api-key',
		auth_token_masked: auth_mode === 'gemini-api-key' ? 'AIza…test' : '',
		models: [{ id: 'gemini-3.1-pro', label: 'Gemini 3.1 Pro' }],
		extra_env
	});

const input = (rows: ProvidersInput['rows']): ProvidersInput => ({
	rows,
	claude: claudeSummary(),
	fal: { keySet: false, masked: '', enabled: true }
});

describe('Google Antigravity rows', () => {
	it('mark a personal sign-in interactive only until the owner lifts it', () => {
		const personal = agy('oauth-personal');
		expect(antigravityGuarded(personal)).toBe(true);
		expect(antigravityGuarded(agy('oauth-personal', { [ANTIGRAVITY_GUARD_KEY]: '1' }))).toBe(false);
		expect(antigravityGuarded(agy('gemini-api-key'))).toBe(false);
		expect(antigravityGuarded(agy('oauth-business'))).toBe(false);

		const views = buildProviders(input([personal, agy('gemini-api-key')]));
		const creds = views.find((p) => p.id === 'antigravity')!.credentials;
		const guarded = creds.find((c) => c.flavor === 'agy-personal')!;
		expect(guarded.name).toBe('Personal Google sign-in');
		expect(guarded.summary).toContain('interactive only');
		const key = creds.find((c) => c.flavor === 'agy-key')!;
		expect(key.kind).toBe('API key');
		expect(key.summary).not.toContain('interactive only');
	});

	it('say a sign-in that is not signed in here needs sign-in, and keep each row on or off by itself', () => {
		const out = { ...agy('oauth-business'), antigravity_signed_in: false };
		const inHere = { ...agy('oauth-personal'), antigravity_signed_in: true };
		const creds = buildProviders(input([out, inHere, agy('gemini-api-key')])).find((p) => p.id === 'antigravity')!.credentials;
		const business = creds.find((c) => c.flavor === 'agy-business')!;
		expect(business.statusText).toBe('Needs sign-in');
		expect(business.status).toBe('warn');
		expect(business.on).toBe(false); // not ready, not counted "in picker"
		expect(business.summary).toContain('needs sign-in');
		expect(business.kind).toBe('Business sign-in');
		const personal = creds.find((c) => c.flavor === 'agy-personal')!;
		expect([personal.statusText, personal.on, personal.kind]).toEqual(['On', true, 'Personal sign-in']);
		// No "Active" (a slot word): Antigravity rows have no one-active-per-kind slot.
		expect(creds.map((c) => c.statusText)).not.toContain('Active');
	});
});
