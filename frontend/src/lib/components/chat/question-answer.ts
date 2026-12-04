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
 * The pairs in an answer to `questions`, or null when `content` is not one.
 *
 * A line that is one of the asked questions starts a pair and every other line
 * belongs to the answer above it, so a written answer may span lines. The
 * split has to be unambiguous: the first line is a question, each question
 * starts at most one pair, in the order asked, and every answer has text. A
 * written answer that repeats a question as a line of its own fails that, and
 * the message stays plain text: still correct, only less tidy.
 */
export function parseQuestionAnswers(content: string, questions: readonly string[]): QuestionAnswerMessage | null {
	if (!questions.length) return null;
	const marker = `${QUESTION_ANSWER_HEADER}\n`;
	// The hand-off note comes first, so the first header is the real one.
	let at = content.startsWith(marker) ? 0 : content.indexOf(`\n${marker}`);
	if (at === -1) return null;
	if (at > 0) at += 1;
	const lead = content.slice(0, at).trim();
	const lines = content.slice(at + marker.length).split('\n');
	const order = new Map<string, number>();
	questions.forEach((question) => { if (!order.has(question)) order.set(question, order.size); });
	const pairs: QuestionAnswerPair[] = [];
	let last = -1;
	for (const line of lines) {
		const position = order.get(line);
		if (position !== undefined) {
			if (position <= last) return null;
			last = position;
			pairs.push({ question: line, answer: '' });
		} else if (!pairs.length) return null;
		else pairs[pairs.length - 1].answer += `${pairs[pairs.length - 1].answer ? '\n' : ''}${line}`;
	}
	// The tray sends every question it asked (answered or skipped), so a real
	// answer names all of them; a partial match is a different request.
	if (pairs.length !== order.size || pairs.some((pair) => !pair.question.trim() || !pair.answer.trim())) return null;
	return { lead, pairs: pairs.map((pair) => ({ question: pair.question, answer: pair.answer.trim() })) };
}

/**
 * The pairs for an answer text, read against the question calls in `messages`
 * before `before`: an answer to an older tray tab skips the newer calls whose
 * questions it does not match. Null when no loaded question call reads it
 * cleanly, or when two calls read it differently (one asked a subset of the
 * other's questions), so the message stays plain text.
 */
export function questionAnswersFor(
	content: string | undefined, messages: readonly ChatMessage[], before = messages.length
): QuestionAnswerMessage | null {
	if (!content?.includes(QUESTION_ANSWER_HEADER)) return null;
	let found: QuestionAnswerMessage | null = null;
	let split = '';
	for (let i = Math.min(before, messages.length) - 1; i >= 0; i--) {
		const asked = askedQuestionTexts(messages[i]);
		const parsed = asked.length ? parseQuestionAnswers(content, asked) : null;
		if (!parsed) continue;
		const key = JSON.stringify(parsed.pairs);
		if (found && key !== split) return null;
		found = parsed;
		split = key;
	}
	return found;
}

/** The pairs for the user message at `index`, or null when it is not an answer. */
export function questionAnswersAt(messages: readonly ChatMessage[], index: number): QuestionAnswerMessage | null {
	const message = messages[index];
	if (message?.role !== 'user') return null;
	return questionAnswersFor(message.content, messages, index);
}
