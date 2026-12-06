import { describe, expect, it } from 'vitest';
import { approvalCardFromRequest, assistantConfirmationText, currentAssistantQuestion, isAssistantConfirm } from './assistant-confirm';
import type { PermissionRequest } from '$lib/api/client';

describe('assistantConfirmationText', () => {
	it('keeps long commands short and backticks from breaking out', () => {
		const sentence = assistantConfirmationText({ tool_name: 'Bash', tool_input: { command: `echo \`x\` ${'y'.repeat(300)}` } });
		expect(sentence.length).toBeLessThan(150);
		expect(sentence.match(/`/g)).toHaveLength(2);
	});
});

describe('a safety check an earlier build marked assistant_confirm', () => {
	const confirm = { question: 'May I continue this turn on another model? Yes or no.' };
	const byTool: PermissionRequest = { request_id: 'g1', tool_name: 'ModelGuardrail', tool_input: {}, assistant_confirm: confirm };
	const byInput: PermissionRequest = { request_id: 'g2', tool_name: 'Other', tool_input: { guardrail: true }, assistant_confirm: confirm };
	const ordinary: PermissionRequest = { request_id: 'b1', tool_name: 'Bash', tool_input: { command: 'ls' }, assistant_confirm: confirm };

	it.each([['tool name', byTool], ['input marker', byInput]])('keeps its buttons, by %s', (_how, request) => {
		// Not asked in words, so ChatView's dialog filter keeps it...
		expect(isAssistantConfirm(request)).toBe(false);
		expect([request].filter((r) => !isAssistantConfirm(r))).toEqual([request]);
		// ...nothing marks it as the question on screen...
		expect(currentAssistantQuestion([request])).toBeNull();
		// ...and the transcript raises no in-words card for it.
		expect(approvalCardFromRequest(request.request_id, { ...request }, [])).toBeNull();
	});

	it('does not stand in front of an ordinary approval asked in words', () => {
		expect(currentAssistantQuestion([byTool, ordinary])?.request.request_id).toBe('b1');
		expect(approvalCardFromRequest('b1', { ...ordinary }, [])).not.toBeNull();
	});
});

describe('currentAssistantQuestion', () => {
	const req = (id: string, confirm?: PermissionRequest['assistant_confirm']): PermissionRequest =>
		({ request_id: id, tool_name: 'Bash', tool_input: { command: `echo ${id}` }, ...(confirm !== undefined ? { assistant_confirm: confirm } : {}) });

	it('shows the oldest marked request in the server wording, one at a time', () => {
		const first = req('one', { question: 'Do you authorize me to run `git push`? Please answer yes or no.', chat_session_id: 'chat-1' });
		const result = currentAssistantQuestion([req('card'), first, req('two', { question: 'Second?' })]);
		expect(result?.request.request_id).toBe('one');
		expect(result?.text).toBe('Do you authorize me to run `git push`? Please answer yes or no.');
	});

	it('falls back to its own wording when the server sent none, and is empty without a marked request', () => {
		expect(currentAssistantQuestion([req('x', {})])?.text).toBe('May I run `echo x`? Yes or no.');
		expect(currentAssistantQuestion([req('card')])).toBeNull();
	});
});
