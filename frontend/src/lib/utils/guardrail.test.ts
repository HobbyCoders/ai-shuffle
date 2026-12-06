import { describe, it, expect } from 'vitest';
import {
	guardrailNoteView,
	guardrailView,
	isGuardrailRequest
} from './guardrail';

const prompt = (input: Record<string, unknown> = {}) => ({
	tool_name: 'ModelGuardrail',
	tool_input: {
		guardrail: true,
		provider: 'anthropic',
		provider_label: 'Anthropic',
		category: 'cyber',
		explanation: 'This request was flagged by our cyber safety classifier.',
		requested_model: 'fake-ai',
		suggested_model: 'fake-ai-safe',
		suggested_by: 'provider',
		partial_output_discarded: false,
		...input
	}
});

describe('isGuardrailRequest', () => {
	it('knows a safety check by tool name or by the input marker', () => {
		expect(isGuardrailRequest(prompt())).toBe(true);
		expect(isGuardrailRequest({ tool_name: 'Other', tool_input: { guardrail: true } })).toBe(true);
		expect(isGuardrailRequest({ tool_name: 'Bash', tool_input: { command: 'ls' } })).toBe(false);
		expect(isGuardrailRequest(null)).toBe(false);
	});
});

describe('guardrailView', () => {
	it('notes an app-picked fallback and a discarded partial reply', () => {
		const view = guardrailView(prompt({ suggested_by: 'app', partial_output_discarded: true }))!;
		expect(view.suggestedByApp).toBe(true);
		expect(view.partialDiscarded).toBe(true);
	});

	it('is null for any other request', () => {
		expect(guardrailView({ tool_name: 'Bash', tool_input: {} })).toBeNull();
	});
});

describe('guardrailNoteView', () => {
	it('says Continued on Y for a continued block', () => {
		const note = guardrailNoteView('guardrail_blocked', {
			outcome: 'continued',
			provider_label: 'Anthropic',
			category: 'bio',
			retry_model: 'fake-ai-safe',
			content: 'Anthropic blocked … Continued this turn on fake-ai-safe.'
		})!;
		expect(note.kind).toBe('continued');
		expect(note.text).toMatch(/^Continued on .+ — Anthropic's safety check blocked the request \(biology\)\.$/);
	});

	it('says Stopped with the reason for a stopped block', () => {
		const denied = guardrailNoteView('guardrail_blocked', {
			outcome: 'stopped',
			provider_label: 'OpenAI',
			reason: 'User denied permission'
		})!;
		expect(denied.kind).toBe('stopped');
		expect(denied.text).toBe("Stopped — OpenAI's safety check blocked the request; you chose Stop.");
		const again = guardrailNoteView('guardrail_blocked', { reason: 'blocked again after a retry' })!;
		expect(again.text).toBe("Stopped — the provider's safety check blocked the request; blocked again after a retry.");
	});
});
