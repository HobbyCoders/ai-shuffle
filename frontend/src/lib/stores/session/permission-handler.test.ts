import { describe, expect, it, vi } from 'vitest';
import { createPermissionHandler } from './permission-handler';

describe('permission-handler', () => {
	it('returns a failed question send so the UI can keep the draft and report it', () => {
		const wsSend = vi.fn(() => false);
		const handler = createPermissionHandler({ wsSend });
		expect(handler.sendUserQuestionResponse('q', 'tool', { Answer: 'yes' }, 'session')).toBe(false);
	});
	it('sends session-scoped permission responses', () => {
		const wsSend = vi.fn(() => true);
		const handler = createPermissionHandler({ wsSend });

		handler.sendPermissionResponse('perm-1', 'allow', 'session', 'npm *', 'session-1');

		expect(wsSend).toHaveBeenCalledWith({
			type: 'permission_response',
			request_id: 'perm-1',
			session_id: 'session-1',
			decision: 'allow',
			remember: 'session',
			pattern: 'npm *',
		});
	});

	it('sends the scope a watch confirmation showed with its answer, and nothing for others', () => {
		const wsSend = vi.fn((_message: Record<string, unknown>) => true);
		const handler = createPermissionHandler({ wsSend });

		handler.sendPermissionResponse('watch-1', 'allow', 'none', undefined, 'session-1', 'Every day at 7:00 AM, tell you about it.');
		handler.sendPermissionResponse('perm-2', 'allow', 'none', undefined, 'session-1');

		const [watch, other] = wsSend.mock.calls.map(([message]) => message);
		expect(watch).toMatchObject({ request_id: 'watch-1', shown_scope: 'Every day at 7:00 AM, tell you about it.' });
		expect(other).toBeDefined();
		expect('shown_scope' in (other ?? {})).toBe(false);
	});

	it('sends session-scoped user question responses', () => {
		const wsSend = vi.fn(() => true);
		const handler = createPermissionHandler({ wsSend });

		handler.sendUserQuestionResponse(
			'question-1',
			'tool-1',
			{ Confirm: 'yes' },
			'session-1'
		);

		expect(wsSend).toHaveBeenCalledWith({
			type: 'user_question_response',
			request_id: 'question-1',
			session_id: 'session-1',
			tool_use_id: 'tool-1',
			answers: { Confirm: 'yes' },
		});
	});

	it('flags a dismissed question so the backend can resolve the tool call', () => {
		const wsSend = vi.fn(() => true);
		const handler = createPermissionHandler({ wsSend });

		handler.sendUserQuestionResponse('question-1', 'tool-1', {}, 'session-1', {
			dismissed: true,
		});

		expect(wsSend).toHaveBeenCalledWith({
			type: 'user_question_response',
			request_id: 'question-1',
			session_id: 'session-1',
			tool_use_id: 'tool-1',
			answers: {},
			dismissed: true,
		});
	});

	it('carries skipped question keys alongside the answered ones', () => {
		const wsSend = vi.fn(() => true);
		const handler = createPermissionHandler({ wsSend });

		handler.sendUserQuestionResponse(
			'question-1',
			'tool-1',
			{ 'Which db?': 'Postgres' },
			'session-1',
			{ skipped: ['Which cache?'] }
		);

		expect(wsSend).toHaveBeenCalledWith({
			type: 'user_question_response',
			request_id: 'question-1',
			session_id: 'session-1',
			tool_use_id: 'tool-1',
			answers: { 'Which db?': 'Postgres' },
			skipped: ['Which cache?'],
		});
	});
});
