/**
 * Reading the user message an answered question becomes.
 *
 * Answering the question tray queues one plain-text message for the agent
 * (`_answer_nonblocking` in app/core/user_question_handler.py):
 *
 *     Answer to your question:
 *     <question>
 *     <answer>
 *     <question>
 *     <answer>
 *
 * sometimes after a hand-off note. The agent reads that text as it is; the
 * transcript shows it as question-and-answer pairs instead of bare lines.
 */

import type { ChatMessage } from '$lib/stores/types';

/** Mirrors the header `_answer_nonblocking` writes. */
export const QUESTION_ANSWER_HEADER = 'Answer to your question:';

/** Mirrors `SKIP_ANSWER_TEXT` (app/core/user_question_handler.py). */
export const QUESTION_SKIPPED_ANSWER = 'User skipped this question.';

export interface QuestionAnswerPair {
	question: string;
	answer: string;
}

export interface QuestionAnswerMessage {
	/** Text before the header (a hand-off note); empty when there is none. */
	lead: string;
	pairs: QuestionAnswerPair[];
}

/** What a question step is called in the transcript, instead of the tool's own name. */
export const QUESTION_STEP_NAME = 'Question';

/** A question step's state until the reader answers it. */
export const QUESTION_WAITING_LABEL = 'Waiting for your answer';

export const isQuestionTool = (name: string | undefined): boolean =>
	name === 'AskUser' || name === 'AskUserQuestion';

/** The question texts a question tool call asked, in order. */
export function askedQuestionTexts(message: ChatMessage | undefined): string[] {
	if (message?.type !== 'tool_use' || !isQuestionTool(message.toolName)) return [];
	const questions = (message.toolInput as { questions?: unknown } | undefined)?.questions;
	if (!Array.isArray(questions)) return [];
	return questions
		.map((q) => (q && typeof q === 'object' ? String((q as { question?: unknown }).question ?? '') : ''))
		.filter(Boolean);
}

/**
 * The pairs in an answer message, or null when `content` is not one.
 *
 * With the asked questions known, a line that is one of them starts a pair and
 * every other line belongs to the answer above it, so a written answer may
 * span lines. Without them (the question is outside the loaded transcript) the
 * lines pair up two by two, and an odd count is left as plain text.
 */
export function parseQuestionAnswers(content: string, questions: readonly string[] = []): QuestionAnswerMessage | null {
	const marker = `${QUESTION_ANSWER_HEADER}\n`;
	let at = content.startsWith(marker) ? 0 : content.lastIndexOf(`\n${marker}`);
	if (at === -1) return null;
	if (at > 0) at += 1;
	const lead = content.slice(0, at).trim();
	const lines = content.slice(at + marker.length).split('\n');
	const pairs: QuestionAnswerPair[] = [];
	const known = new Set(questions);
	if (known.size) {
		for (const line of lines) {
			if (known.has(line)) pairs.push({ question: line, answer: '' });
			else if (!pairs.length) return null;
			else pairs[pairs.length - 1].answer += `${pairs[pairs.length - 1].answer ? '\n' : ''}${line}`;
		}
	} else {
		if (lines.length % 2) return null;
		for (let i = 0; i < lines.length; i += 2) pairs.push({ question: lines[i], answer: lines[i + 1] });
	}
	if (!pairs.length || pairs.some((pair) => !pair.question.trim())) return null;
	return { lead, pairs: pairs.map((pair) => ({ question: pair.question, answer: pair.answer.trim() })) };
}

/**
 * The pairs for the user message at `index`, read against the nearest
 * question tool call above it, or null when the message is not an answer.
 */
export function questionAnswersAt(messages: readonly ChatMessage[], index: number): QuestionAnswerMessage | null {
	const message = messages[index];
	if (message?.role !== 'user' || !message.content?.includes(QUESTION_ANSWER_HEADER)) return null;
	for (let i = index - 1; i >= 0; i--) {
		const asked = askedQuestionTexts(messages[i]);
		if (asked.length) return parseQuestionAnswers(message.content, asked) ?? parseQuestionAnswers(message.content);
	}
	return parseQuestionAnswers(message.content);
}
