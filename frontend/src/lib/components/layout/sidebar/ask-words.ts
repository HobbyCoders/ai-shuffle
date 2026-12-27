import { hasComposerDraft } from '$lib/stores/session/composer-suggestion';

/** A kept new-chat draft as one line of words, or null when there is none. */
export function draftWords(draft: string | null | undefined): string | null {
	if (!draft || !hasComposerDraft(draft)) return null;
	let words = draft;
	try {
		const doc = JSON.parse(draft);
		if (doc?.type === 'doc') {
			const read = (node: { text?: string; content?: unknown[] }): string =>
				node.text ?? (node.content ?? []).map((child) => read(child as Parameters<typeof read>[0])).join(' ');
			words = read(doc);
		}
	} catch {
		/* plain text */
	}
	return words.replace(/\s+/g, ' ').trim() || 'Unsent draft';
}
