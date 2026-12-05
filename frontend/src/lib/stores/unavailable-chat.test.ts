import { describe, expect, it, beforeEach } from 'vitest';
import { get } from 'svelte/store';
import {
	markChatUnavailable,
	clearUnavailableChat
} from './unavailable-chat';
import { pendingDeepLink } from './pending-deep-link';

describe('unavailable-chat', () => {
	beforeEach(() => {
		clearUnavailableChat();
		pendingDeepLink.set(null);
	});

	it('releases the pending deep link it answers, and only that one', () => {
		pendingDeepLink.set('abc123');
		markChatUnavailable('other');
		expect(get(pendingDeepLink)).toBe('abc123');
		markChatUnavailable('abc123');
		expect(get(pendingDeepLink)).toBeNull();
	});
});
