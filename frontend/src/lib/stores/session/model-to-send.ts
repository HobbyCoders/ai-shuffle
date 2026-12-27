/**
 * Which model a send names. The sender puts it in the request and the usage
 * popover reads it to know who will pay, so the two cannot disagree.
 */
import { getDefaultModel, getServerDefaultModel } from '$lib/constants/models';
import type { ActiveSessionState } from '../active-session';

/** A first send that makes a worktree and leaves its branch name to be generated. */
export function autoNamesWorktree(
	state: Pick<ActiveSessionState, 'sessionId' | 'worktreeIntent' | 'worktreeMode' | 'worktreeBranch'>
): boolean {
	return !state.sessionId && state.worktreeIntent === 'worktree' && state.worktreeMode !== 'existing' && !state.worktreeBranch;
}

/** The model the request names, or null: the worker that runs the chat then uses the chat's own, else its default. */
export function modelToSend(
	state: Pick<ActiveSessionState, 'sessionId' | 'modelOverride' | 'worktreeIntent' | 'worktreeMode' | 'worktreeBranch'>
): string | null {
	if (state.modelOverride) return state.modelOverride;
	// An open chat has its model saved; an auto-named worktree's request carries only a picked one.
	if (state.sessionId || autoNamesWorktree(state)) return null;
	// A new chat shows the default of a provider that can run. When the
	// server's own default belongs to one that cannot (only OpenAI is
	// connected, the server still says Claude), send what the picker shows.
	const shown = getDefaultModel();
	return shown && shown !== getServerDefaultModel() ? shown : null;
}
