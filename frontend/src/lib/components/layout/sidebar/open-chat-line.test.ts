import { describe, expect, it } from 'vitest';
import { openChatLine, type OpenChatState } from './open-chat-line';
import { draftWords } from './ask-words';

const running = (toolName: string, toolInput: Record<string, unknown>) =>
	({ role: 'assistant', type: 'tool_use', toolStatus: 'running', toolName, toolInput });
const state = (value: Record<string, unknown>) => value as unknown as OpenChatState;

describe('the open chat’s line in its row', () => {
	it('says what is being asked', () => {
		expect(openChatLine(state({ pendingQuestions: [{ questions: [{ question: 'Which  colour?' }] }] }), 'has_question')).toBe('Which colour?');
		expect(openChatLine(state({ pendingQuestions: [] }), 'has_question')).toBeNull();
		expect(openChatLine(state({ pendingPermissions: [] }), 'needs_permission')).toBeNull();
	});

	it('names the tool that runs now, and only one of this turn', () => {
		const messages = [{ role: 'user' }, running('Read', { file_path: 'src/lib/query.ts' })];
		expect(openChatLine(state({ messages }), 'working')).toBe('Reading query.ts');
		expect(openChatLine(state({ messages: [...messages, { role: 'user' }] }), 'working')).toBeNull();
		expect(openChatLine(state({ messages }), 'done')).toBeNull();
	});
});

describe('a kept draft as one line', () => {
	it('reads the words out of an editor document', () => {
		const doc = (text: string) => JSON.stringify({ type: 'doc', content: [{ type: 'paragraph', content: text ? [{ type: 'text', text }] : [] }] });
		expect(draftWords(doc('Fix the  footer'))).toBe('Fix the footer');
		expect(draftWords(doc(''))).toBeNull();
		expect(draftWords(null)).toBeNull();
	});
});
