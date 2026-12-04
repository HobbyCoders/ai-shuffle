import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '$lib/stores/types';
import { askedQuestionTexts, parseQuestionAnswers, questionAnswersAt } from './question-answer';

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

	it('pairs lines two by two when the questions are not known', () => {
		const content = `Answer to your question:\n${COLOUR}\nTeal\n${POSITION}\nTop`;
		expect(parseQuestionAnswers(content)?.pairs).toEqual([
			{ question: COLOUR, answer: 'Teal' },
			{ question: POSITION, answer: 'Top' }
		]);
		expect(parseQuestionAnswers(`Answer to your question:\n${COLOUR}\nAmber\nbut softer`)).toBeNull();
	});

	it('leaves anything else as plain text', () => {
		expect(parseQuestionAnswers('Please answer to your question: soon')).toBeNull();
		expect(parseQuestionAnswers(`Answer to your question:\nSomething else\nTeal`, [COLOUR])).toBeNull();
		expect(parseQuestionAnswers('Answer to your question:')).toBeNull();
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

	it('leaves an ordinary prompt alone', () => {
		expect(questionAnswersAt([ask([COLOUR]), user('Teal please')], 1)).toBeNull();
	});
});
