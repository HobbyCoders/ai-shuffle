import { beforeEach, describe, expect, it } from 'vitest';
import { acceptUserEvent, resetUserEventDedupe } from './user-event-dedupe';

describe('row updates heard on two sockets', () => {
	beforeEach(() => resetUserEventDedupe());

	it('drops the copy from the other socket once', () => {
		const rename = { type: 'user_session_updated', session_id: 'chat', updates: { title: 'x' } };
		expect(acceptUserEvent(rename, 'chat')).toBe(true);
		expect(acceptUserEvent(rename, 'global')).toBe(false);
		expect(acceptUserEvent(rename, 'global')).toBe(true);
	});
});
