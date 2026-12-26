/** The "+" on a project heading, against the real new-chat restore. */
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: vi.fn().mockResolvedValue({}) }));
});
const banner = vi.hoisted(() => vi.fn());
vi.mock('$lib/stores/notifications', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/stores/notifications')>();
	return { ...actual, notify: Object.assign(vi.fn(), actual.notify, { banner }) };
});

import { activeSession } from '$lib/stores/active-session';
import { startChatIn } from './start-chat-in';

const start = () => void activeSession.newChat();
const place = (project: string) => ({ project, projectV2Id: null });

beforeEach(() => {
	activeSession.setDraft('');
	activeSession.newChat();
	activeSession.newChat();
	banner.mockReset();
});

describe('startChatIn', () => {
	it('starts in the tapped project when nothing was being written', () => {
		activeSession.setProject('alpha', null, { user: true });
		startChatIn(start, place('beta'));
		expect(activeSession.current.project).toBe('beta');
		expect(banner).not.toHaveBeenCalled();
	});

	it('leaves an unsent draft in the project it was written for, and says so', () => {
		activeSession.setProject('alpha', null, { user: true });
		activeSession.setDraft('Fix the login page');
		startChatIn(start, place('beta'));
		expect(activeSession.current.project).toBe('alpha');
		expect(activeSession.current.draft).toBe('Fix the login page');
		expect(banner).toHaveBeenCalledOnce();

		banner.mockReset();
		startChatIn(start, null);
		expect(activeSession.current.project).toBe('alpha');
		expect(banner).toHaveBeenCalledOnce();
	});

	it('says nothing when the draft is already in the tapped project', () => {
		activeSession.setProject('alpha', null, { user: true });
		activeSession.setDraft('Fix the login page');
		startChatIn(start, place('alpha'));
		expect(activeSession.current.draft).toBe('Fix the login page');
		expect(banner).not.toHaveBeenCalled();
	});

	it('takes a draft with no project into the tapped one', () => {
		activeSession.setDraft('Fix the login page');
		startChatIn(start, place('beta'));
		expect(activeSession.current.project).toBe('beta');
		expect(activeSession.current.draft).toBe('Fix the login page');
	});
});
