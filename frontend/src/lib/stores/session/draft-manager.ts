/**
 * Draft Manager — Ephemeral UI state, system messages and reload.
 *
 * Handles:
 * - Draft text, scroll position, error clearing
 * - System message injection
 * - Pending interrupt prompt clearing
 * - Session reload
 *
 * Plain .ts file — no $state/$derived/$effect runes (rune-free so it can be imported before component init).
 */

import type { ActiveSessionState } from '../active-session';
import type { MessageType } from '../types';

// ─── Interfaces ──────────────────────────────────────────────────────────────

interface DraftManagerDeps {
	update: (fn: (s: ActiveSessionState) => ActiveSessionState) => void;
	getState: () => ActiveSessionState;
	/** Explicit full from_seq=0 hydration for user-requested reloads. */
	feedRestart: (sessionId: string) => void;
	/** Gap-free resume at the current cursor; does not reset transcript state. */
	feedRevive: (sessionId: string) => void;
}

// ─── Factory ─────────────────────────────────────────────────────────────────

/** Disambiguates system messages added within the same millisecond — the
 *  transcript is a keyed each block, so a repeated id breaks rendering. */
let systemMessageSeq = 0;

export function createDraftManager(deps: DraftManagerDeps) {
	const { update, getState, feedRestart, feedRevive } = deps;

	return {
		setDraft(text: string) {
			update(s => ({ ...s, draft: text }));
		},

		setPendingRestorePrompt(prompt: string, uploadPaths?: string[], uploadReferences?: import('$lib/api/rewind').UploadReference[]) {
			// Adds to words not yet taken: two restores can finish before a composer
			// runs, and by then the server has dropped both rows.
			update(s => {
				const paths = [...(s.pendingRestoreUploadPaths ?? []), ...(uploadPaths ?? [])];
				return {
					...s,
					pendingRestorePrompt: [s.pendingRestorePrompt, prompt].filter(Boolean).join('\n\n'),
					pendingRestoreUploadPaths: paths.length > 0 ? paths : undefined,
                    pendingRestoreUploadReferences: [...(s.pendingRestoreUploadReferences ?? []), ...(uploadReferences ?? [])]
				};
			});
		},

		clearPendingRestorePrompt() {
			update(s => s.pendingRestorePrompt != null || s.pendingRestoreUploadPaths?.length
				? { ...s, pendingRestorePrompt: null, pendingRestoreUploadPaths: undefined, pendingRestoreUploadReferences: undefined } : s);
		},

		setScrollTop(pos: number) {
			update(s => ({ ...s, scrollTop: pos }));
		},

		clearError() {
			update(s => ({ ...s, error: null, forkOfferSessionId: null }));
		},

		clearWorktreeError() {
			update(s => ({ ...s, worktreeError: null }));
		},

		/** The log just gained an event this view must show now: read on from the
		 * cursor. Rows stay on screen, nothing reloads, and the reducer folds what
		 * arrives exactly as a replay would. Without a bound session, a no-op. */
		catchUpTranscript() {
			const state = getState();
			if (state.sessionId) feedRevive(state.sessionId);
		},

		/** A rewrite invalidates the transcript; mirror freshness does not.
		 * The existing SSE reader already follows every replicated event. Keep
		 * its reducer and cursor through the opening checkpoint; an epoch change
		 * still arrives independently as a feed `reset`.
		 * VITE_PERF_KEEP_MIRROR_CACHE=0 restores the legacy opening replay. */
		reloadSession(_forceJsonl = false, reason: 'rewrite' | 'mirror-caught-up' = 'rewrite') {
			if (reason === 'mirror-caught-up' && import.meta.env.VITE_PERF_KEEP_MIRROR_CACHE !== '0') return;
			const state = getState();
			if (state.sessionId) {
				feedRestart(state.sessionId);
			}
		},

		addSystemMessage(content: string, subtype?: string) {
			update(s => ({
				...s,
				messages: [...s.messages, {
					id: `system-${Date.now()}-${++systemMessageSeq}`,
					role: 'system' as const,
					content,
					type: 'system' as MessageType,
					systemSubtype: subtype,
				}]
			}));
		},
	};
}
