import { describe, expect, it } from 'vitest';
import {
	availableScopes,
	canRemember,
	rememberFor
} from './permission-scope';

const ALL = ['none', 'session', 'profile'];
const bash = (over: Record<string, unknown> = {}) => ({ tool_name: 'Bash', remember_scopes: ALL, ...over });

describe('availableScopes', () => {
	it('lists what the server offers, in display order, always starting with once', () => {
		expect(availableScopes(bash())).toEqual(['none', 'session', 'profile']);
		expect(availableScopes(bash({ remember_scopes: ['profile', 'none'] }))).toEqual(['none', 'profile']);
		expect(availableScopes(bash({ remember_scopes: ['session'] }))).toEqual(['none', 'session']);
	});

	it('treats a missing, empty or unknown list as this request only', () => {
		expect(availableScopes({ tool_name: 'Bash' })).toEqual(['none']);
		expect(availableScopes(bash({ remember_scopes: null }))).toEqual(['none']);
		expect(availableScopes(bash({ remember_scopes: [] }))).toEqual(['none']);
		expect(availableScopes(bash({ remember_scopes: ['forever', 'global'] }))).toEqual(['none']);
		expect(canRemember({ tool_name: 'Bash' })).toBe(false);
	});

	it('never offers a kept answer for a model switch or a relayed prompt', () => {
		expect(availableScopes(bash({ tool_name: 'ModelSwitch' }))).toEqual(['none']);
		expect(availableScopes(bash({ tool_name: 'UsageReset' }))).toEqual(['none']);
		expect(availableScopes(bash({ provider_agent: { remote_approval_id: 'r1', worker_name: 'Box' } }))).toEqual(['none']);
		// A local subagent's prompt (no relay id) keeps the choice.
		expect(canRemember(bash({ provider_agent: { worker_session_id: 'c1' } }))).toBe(true);
	});
});

describe('rememberFor: the choice to the remember value sent', () => {
	it.each([
		['none', 'none'],
		['session', 'session'],
		['profile', 'profile']
	] as const)('sends %s as %s when offered', (choice, sent) => {
		expect(rememberFor(choice, bash())).toBe(sent);
	});

	it('falls back to once when the choice is not offered', () => {
		expect(rememberFor('profile', bash({ remember_scopes: ['none', 'session'] }))).toBe('none');
		expect(rememberFor('session', { tool_name: 'Bash' })).toBe('none');
		expect(rememberFor('profile', bash({ tool_name: 'ModelSwitch' }))).toBe('none');
	});
});
