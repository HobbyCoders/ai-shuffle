import { describe, expect, it } from 'vitest';
import { classifyChatSurface } from '$lib/components/layout/chat-empty-state';
import {
	claimBootNavigation, claimBootSettingsLink, deepLinkLoading, registerBootNavigationClaim, releaseBootNavigationClaim,
} from './pending-deep-link';

describe('the reader claiming boot navigation', () => {
	it("the rail's Chats claims only a Settings page boot still owes, once", () => {
		const claims: string[] = [];
		const owes = () => claims.push('settings');
		registerBootNavigationClaim(owes, true);
		claimBootSettingsLink();
		claimBootSettingsLink(); // already claimed: the Settings page is no longer owed
		releaseBootNavigationClaim(owes);
		// A chat link (or no address) owes no Settings page: Chats only scrolls.
		const chatLink = () => claims.push('chat');
		registerBootNavigationClaim(chatLink, false);
		claimBootSettingsLink();
		claimBootNavigation(); // Back to chats still claims it
		releaseBootNavigationClaim(chatLink);
		claimBootNavigation(); // boot let go: nothing
		expect(claims).toEqual(['settings', 'chat']);
	});

	it('an earlier boot letting go keeps a later boot owed its Settings page', () => {
		const claims: string[] = [];
		const earlier = () => claims.push('earlier');
		const later = () => claims.push('later');
		registerBootNavigationClaim(earlier, true);
		registerBootNavigationClaim(later, true);
		releaseBootNavigationClaim(earlier);
		claimBootSettingsLink();
		releaseBootNavigationClaim(later);
		expect(claims).toEqual(['later']);
	});
});

describe('pending deep link', () => {
	it('presents an unbound chat as loading, not New Chat, while the link is pending', () => {
		const surface = (pending: string | null, sessionId: string | null) =>
			classifyChatSurface({
				sessionId,
				messageCount: 0,
				isRestoringSession: false,
				isLoadingSession: deepLinkLoading(pending, sessionId),
			});
		// Boot has read the link; init and the first loads are still running.
		expect(surface('abc', null)).toBe('loading');
		// A restored session that is not the link's target is about to be replaced.
		expect(surface('abc', 'other')).toBe('loading');
		// No link: the ordinary New Chat hero.
		expect(surface(null, null)).toBe('new');
		// Once the linked session is bound, its own loading flags take over.
		expect(deepLinkLoading('abc', 'abc')).toBe(false);
	});
});
