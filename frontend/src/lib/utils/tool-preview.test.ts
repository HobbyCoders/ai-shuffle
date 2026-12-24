/**
 * The work-log row has room for one short string, so these pin which argument
 * each tool contributes — the identifying one, not merely the first present.
 */
import { describe, it, expect } from 'vitest';
import type { ChatMessage } from '$lib/stores/types';
import { liveToolLabel, runningToolName } from './tool-preview';

describe('live tool labels and state', () => {
	it('names command programs without exposing the full command', () => {
		expect(liveToolLabel('Bash', { command: 'pnpm test -- --run' })).toBe('Running pnpm');
		expect(liveToolLabel('Bash', { command: 'sudo -u web env NODE_ENV=test npm run build' })).toBe('Running npm');
		expect(liveToolLabel('Bash', undefined, '{"command":"git status --short"'))
			.toBe('Running git');
	});
});

describe('the tool a waiting message is told about', () => {
	let n = 0;
	const row = (over: Partial<ChatMessage>): ChatMessage =>
		({ id: `m${n++}`, role: 'assistant', type: 'text', content: '', ...over }) as ChatMessage;
	const call = (over: Partial<ChatMessage> = {}) =>
		row({ type: 'tool_use', toolName: 'Bash', toolInput: { command: 'ls' }, toolStatus: 'running', ...over });

	it('names the one call that is open', () => {
		const done = call({ toolName: 'Read', toolStatus: 'complete' });
		expect(runningToolName([row({ role: 'user' }), done, call()])).toBe('Bash');
		expect(runningToolName([row({ role: 'user' }), done])).toBeNull();
	});

	it('names none of several open calls, because all of a batch read running', () => {
		expect(runningToolName([call(), call({ toolName: 'Read' })])).toBeNull();
		expect(runningToolName([call(), row({ type: 'subagent', agentStatus: 'running' })])).toBeNull();
	});

	it('names the call a code-mode cell is making, but not one batched beside the cell', () => {
		const cell = call({ toolName: 'run_python', toolInput: { code: 'x' }, partialToolInput: '{"code":"x"}' });
		expect(runningToolName([cell, call()])).toBe('Bash');
		expect(runningToolName([cell, call({ partialToolInput: '{"command":"ls"}' })])).toBeNull();
		expect(runningToolName([cell, call({ toolInput: {} })])).toBeNull();
		expect(runningToolName([cell, call(), call()])).toBeNull();
	});

	it('does not name a call that is still being written', () => {
		expect(runningToolName([call({ toolInput: undefined, partialToolInput: '{"comm' })])).toBeNull();
	});

	it('looks no further back than the last message the user sent', () => {
		expect(runningToolName([call(), row({ role: 'user' })])).toBeNull();
	});
});
