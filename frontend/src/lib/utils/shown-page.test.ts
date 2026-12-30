import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '$lib/stores/types';
import { shownPage } from './shown-page';

const id = 'a'.repeat(64);
const row = (over: Partial<ChatMessage> = {}) => ({
	id: 'page', role: 'assistant', content: '', type: 'tool_use', toolId: 't1',
	toolName: 'mcp__builtins__ShowPage', toolInput: { title: 'Weekly signups' },
	toolStatus: 'complete', toolResult: JSON.stringify({ success: true, page_id: id, note: 'Shown.' }), ...over
}) as ChatMessage;

describe('a page shown in the chat', () => {
	it.each([
		'mcp__builtins__ShowPage', 'mcp__fluid_bundled__mcp__builtins__ShowPage'
	])('is recognised from %s', (toolName) => {
		expect(shownPage(row({ toolName }))).toEqual({ href: `/api/v1/artifacts/${id}`, filename: 'Weekly signups.html' });
	});

	it('holds a place while the call runs, even before its input is complete', () => {
		expect(shownPage(row({ toolStatus: 'running', toolResult: undefined }))).toEqual({ href: null, filename: 'Weekly signups.html' });
		expect(shownPage(row({ toolStatus: 'running', toolInput: undefined }))?.filename).toBe('Page.html');
	});

	it('reads a result an engine wrapped in its own text', () => {
		expect(shownPage(row({ toolResult: JSON.stringify({ output: row().toolResult }) }))?.href).toContain(id);
	});

	it('leaves a failed call, a call without a page and other tools as ordinary rows', () => {
		for (const over of [
			{ toolStatus: 'error' as const, toolResult: '{"success": false, "error": "The page is empty."}' },
			{ toolStatus: 'error' as const },
			{ toolResult: '{"success": true}' },
			{ toolResult: '{"page_id": "../../etc"}' },
			{ toolName: 'Read' }, { toolName: 'NotShowPage' }, { toolName: 'ShowPage' },
			{ toolName: 'mcp__other__ShowPage' }, { toolName: 'mcp__fluid_bundled__mcp__other__ShowPage' },
			{ toolName: 'mcp__other__ShowPage', toolStatus: 'running' as const, toolResult: undefined }
		]) expect(shownPage(row(over)), JSON.stringify(over)).toBeNull();
	});

	it('names a download safely', () => {
		expect(shownPage(row({ toolInput: { title: ' Q3: a/b\n"plan"... ' } }))?.filename).toBe('Q3 a b plan.html');
	});
});
