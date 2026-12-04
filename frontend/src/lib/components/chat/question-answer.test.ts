import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '$lib/stores/types';
import { askedQuestionTexts, parseQuestionAnswers, questionAnswersAt, questionAnswersFor } from './question-answer';

const COLOUR = 'Which colour should the banner use?';
const POSITION = 'Where should the banner go?';

describe('parseQuestionAnswers', () => {
	it('pairs each asked question with its answer', () => {
		const content = `Answer to your question:\n${COLOUR}\nTeal\n${POSITION}\nUser skipped this question.`;
		expect(parseQuestionAnswers(content, [COLOUR, POSITION])).toEqual({
			lead: '',
			pairs: [
				{ question: COLOUR, answer: 'Teal' },
				{ question: POSITION, answer: 'User skipped this question.' }
			]
		});
	});

	it('keeps a written answer that spans lines with its question', () => {
		const content = `Answer to your question:\n${COLOUR}\nAmber\nbut softer\n${POSITION}\nTop`;
		expect(parseQuestionAnswers(content, [COLOUR, POSITION])?.pairs).toEqual([
			{ question: COLOUR, answer: 'Amber\nbut softer' },
			{ question: POSITION, answer: 'Top' }
		]);
	});

	it('keeps a hand-off note before the header as the lead', () => {
		const content = `Picked up on this machine.\n\nAnswer to your question:\n${COLOUR}\nTeal`;
		expect(parseQuestionAnswers(content, [COLOUR])).toEqual({
			lead: 'Picked up on this machine.',
			pairs: [{ question: COLOUR, answer: 'Teal' }]
		});
	});

	it('stays plain text when the questions are not known', () => {
		expect(parseQuestionAnswers(`Answer to your question:\n${COLOUR}\nTeal\n${POSITION}\nTop`, [])).toBeNull();
	});

	it('stays plain text when a written answer repeats a question as a line', () => {
		const asked = 'What changed?';
		const content = `Answer to your question:\n${asked}\nUse this heading verbatim:\n${asked}\nThen list the fixes.`;
		expect(parseQuestionAnswers(content, [asked])).toBeNull();
		// Another question's text inside an answer: that question then starts twice.
		const crossed = `Answer to your question:\n${COLOUR}\nTeal, as in\n${POSITION}\n${POSITION}\nTop`;
		expect(parseQuestionAnswers(crossed, [COLOUR, POSITION])).toBeNull();
		expect(parseQuestionAnswers(`Answer to your question:\n${POSITION}\nTop\n${COLOUR}\nTeal`, [COLOUR, POSITION])).toBeNull();
	});

	it('reads the first header, so an answer that quotes the header stays inside its pair', () => {
		const content = `Answer to your question:\n${COLOUR}\nThe line\nAnswer to your question:\nis what you sent`;
		expect(parseQuestionAnswers(content, [COLOUR])?.pairs).toEqual([
			{ question: COLOUR, answer: 'The line\nAnswer to your question:\nis what you sent' }
		]);
	});

	it('leaves anything else as plain text', () => {
		expect(parseQuestionAnswers('Please answer to your question: soon', [COLOUR])).toBeNull();
		expect(parseQuestionAnswers(`Answer to your question:\nSomething else\nTeal`, [COLOUR])).toBeNull();
		expect(parseQuestionAnswers('Answer to your question:', [COLOUR])).toBeNull();
	});
});

describe('askedQuestionTexts', () => {
	it('reads the questions of a question tool call only', () => {
		const ask = { role: 'assistant', type: 'tool_use', content: '', toolName: 'AskUser', toolInput: { questions: [{ question: COLOUR }, { question: POSITION }] } } as unknown as ChatMessage;
		expect(askedQuestionTexts(ask)).toEqual([COLOUR, POSITION]);
		expect(askedQuestionTexts({ ...ask, toolName: 'Read' } as ChatMessage)).toEqual([]);
		expect(askedQuestionTexts(undefined)).toEqual([]);
	});
});

describe('questionAnswersAt', () => {
	const ask = (questions: string[]): ChatMessage => ({
		id: 't1', role: 'assistant', type: 'tool_use', content: '', toolName: 'AskUser', toolId: 'tool-1',
		toolInput: { questions: questions.map((question) => ({ question, options: [] })) }
	}) as ChatMessage;
	const user = (content: string): ChatMessage => ({ id: 'u', role: 'user', type: 'text', content }) as ChatMessage;

	it('reads an answer against the question call above it', () => {
		const messages = [user('go'), ask([COLOUR, POSITION]), user(`Answer to your question:\n${COLOUR}\nAmber\nsoft\n${POSITION}\nTop`)];
		expect(questionAnswersAt(messages, 2)?.pairs).toEqual([
			{ question: COLOUR, answer: 'Amber\nsoft' },
			{ question: POSITION, answer: 'Top' }
		]);
	});

	it('reads an answer to an older tray tab against its own call, past a newer one', () => {
		const newer = { ...ask(['Which theme?']), id: 't2', toolId: 'tool-2' } as ChatMessage;
		const messages = [ask([COLOUR]), newer, user(`Answer to your question:\n${COLOUR}\nTeal`)];
		expect(questionAnswersAt(messages, 2)?.pairs).toEqual([{ question: COLOUR, answer: 'Teal' }]);
	});

	it('reads an older tab against its own call when a newer one shares a question', () => {
		const SIZE = 'How big should it be?';
		const newer = { ...ask([COLOUR, SIZE]), id: 't2', toolId: 'tool-2' } as ChatMessage;
		const messages = [ask([COLOUR, POSITION]), newer, user(`Answer to your question:\n${COLOUR}\nTeal\n${POSITION}\nTop`)];
		expect(questionAnswersAt(messages, 2)?.pairs).toEqual([
			{ question: COLOUR, answer: 'Teal' },
			{ question: POSITION, answer: 'Top' }
		]);
	});

	it('needs every question a call asked, and stays plain text when two calls split it differently', () => {
		// The newer call asked only Colour: alone it would swallow the Position pair.
		const newer = { ...ask([COLOUR]), id: 't2', toolId: 'tool-2' } as ChatMessage;
		const content = `Answer to your question:\n${COLOUR}\nTeal\n${POSITION}\nTop`;
		expect(parseQuestionAnswers(`Answer to your question:\n${COLOUR}\nTeal`, [COLOUR, POSITION])).toBeNull();
		expect(questionAnswersAt([ask([COLOUR, POSITION]), newer, user(content)], 2)).toBeNull();
	});

	it('stays plain text when the question call is not loaded', () => {
		expect(questionAnswersAt([user(`Answer to your question:\n${COLOUR}\nTeal`)], 0)).toBeNull();
	});

	it('reads a queued answer against the whole transcript', () => {
		expect(questionAnswersFor(`Answer to your question:\n${COLOUR}\nTeal`, [ask([COLOUR]), user('go on')])?.pairs)
			.toEqual([{ question: COLOUR, answer: 'Teal' }]);
	});

	it('leaves an ordinary prompt alone', () => {
		expect(questionAnswersAt([ask([COLOUR]), user('Teal please')], 1)).toBeNull();
	});
});
