/**
 * Payload-shape tests for executeRewind — pins how a rewind names its message.
 *
 * Live v2 `message.user` events carry no JSONL uuid, so uuid-less USER prompts
 * name their row's durable id, with their text as a second check. A position
 * is never sent: the page may hold only part of the chat. The uuid path must
 * stay byte-identical for existing callers.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';

const apiPostMock = vi.fn(async (_path: string, _body: unknown) => ({ success: true }));
vi.mock('$lib/api/client', () => ({
	api: { post: (path: string, body: unknown) => apiPostMock(path, body) },
}));

import { executeRewind } from './rewind';

beforeEach(() => {
	apiPostMock.mockClear();
});

describe('executeRewind payload shape', () => {
	it('restores an unsent row by durable id, never by transcript content', async () => {
		await executeRewind('s1', '', false, 'user', null, null, 'unsent-id');
		expect(apiPostMock.mock.calls[0][1]).toEqual({target_uuid:'', restore_chat:false, restore_files:false,
			include_response:false, target_role:'user', target_not_sent_id:'unsent-id'});
	});
	it('uuid present → uuid payload, no content fields (existing callers unchanged)', async () => {
		await executeRewind('sess-1', 'uuid-abc', true, 'assistant');

		expect(apiPostMock).toHaveBeenCalledTimes(1);
		const [path, body] = apiPostMock.mock.calls[0] as unknown as [string, Record<string, unknown>];
		expect(path).toBe('/commands/rewind/execute/sess-1');
		expect(body).toEqual({
			target_uuid: 'uuid-abc',
			restore_chat: true,
			restore_files: false,
			include_response: true,
			target_role: 'assistant',
		});
		expect(body).not.toHaveProperty('target_event_id');
		expect(body).not.toHaveProperty('target_content');
	});

	it('no uuid → the row\'s durable id and its text, never a count', async () => {
		await executeRewind('sess-1', '', false, 'user', 'event-7', 'the repeated prompt');

		const [path, body] = apiPostMock.mock.calls[0] as unknown as [string, Record<string, unknown>];
		expect(path).toBe('/commands/rewind/execute/sess-1');
		expect(body).toEqual({
			target_uuid: '',
			restore_chat: true,
			restore_files: false,
			include_response: false,
			target_role: 'user',
			target_event_id: 'event-7',
			target_content: 'the repeated prompt',
		});
	});

	it('uuid present wins over a supplied row id', async () => {
		await executeRewind('sess-1', 'uuid-abc', false, 'user', 'event-7', 'some prompt');

		const [, body] = apiPostMock.mock.calls[0] as unknown as [string, Record<string, unknown>];
		expect(body.target_uuid).toBe('uuid-abc');
		expect(body).not.toHaveProperty('target_event_id');
		expect(body).not.toHaveProperty('target_content');
	});
});
