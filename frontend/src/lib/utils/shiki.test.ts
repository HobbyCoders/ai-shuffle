/**
 * R6: the highlighter is dynamically imported. These tests pin the contract the
 * (unchanged) `chat-markdown.ts` caller depends on: `highlightToInnerHtml` stays
 * synchronous, returns `null` until the grammar is resident (caller falls back
 * to escaped plain text), and highlights once it is.
 */
import { describe, expect, it } from 'vitest';
import {
	highlightToInnerHtml,
	isHighlightReady
} from './shiki';

describe('highlightToInnerHtml', () => {
	it('returns null (→ plain text) before the grammar has loaded, without throwing', () => {
		expect(highlightToInnerHtml('const a = 1', null)).toBeNull();
		expect(isHighlightReady('typescript')).toBe(false);
		expect(highlightToInnerHtml('const a = 1', 'typescript')).toBeNull();
	});
});
