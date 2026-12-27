/**
 * Precondition guards for sending a chat message.
 *
 * These mirror the early-return checks that used to live inline in
 * `ChatInput.handleSubmit`. Pulling them out keeps a single, testable source of
 * truth for *why* a send is blocked — so the UI can surface the reason with a
 * toast instead of silently swallowing the click (which read as a dead app).
 *
 * The order matters and is preserved exactly from the original inline guards:
 *   empty composer → upload in flight → dictation → worktree being created → no agent → no project.
 */
import type { NotificationSeverity } from '$lib/stores/notifications';
import type { SessionMode } from '$lib/stores/sessionMode.svelte';

/** A user-facing reason a send was blocked, or `null` for a silent block. */
export interface SubmitBlock {
	/**
	 * The toast to surface. `null` means block silently: the composer is empty,
	 * so there is nothing to send and no cue is warranted.
	 */
	notice: { message: string; tone: NotificationSeverity } | null;
}

/** Only a part of the message is there while the phone composer hears or writes down words. */
export const DICTATING_NOTICE = { message: 'Finish dictating, then send.', tone: 'info' } as const;

/** The slice of ChatInput state the guards need. */
export interface SubmitGuardInput {
	/** Whether the composer has non-whitespace content to send. */
	hasPrompt: boolean;
	/** A file upload is in flight. */
	isUploading: boolean;
	/** The phone composer is still hearing or writing down words: only a part of the message is there. */
	isDictating?: boolean;
	/** A worktree is being auto-created from the pending message. */
	isCreatingWorktree: boolean;
	/** A profile is selected. */
	hasProfile: boolean;
	/**
	 * Any agent exists to select. The app seeds none, so "pick an agent" is
	 * advice the user cannot follow on a fresh install — they have to make one
	 * first, and the toast has to say so.
	 */
	hasAnyProfile: boolean;
	/** A project is selected. */
	hasProject: boolean;
	/**
	 * The lane this composer belongs to. Only the code lane has a project to
	 * select, so only the code lane can be blocked for the lack of one — see the
	 * project guard below. Defaults to 'code' so the pre-lanes callers keep their
	 * behaviour.
	 */
	mode?: SessionMode;
	/**
	 * The composer is bound to an existing chat. Its project is fixed: the open
	 * chat offers no project picker, so a bound chat with no project (its
	 * project was deleted, which leaves the chat's project NULL) is sent as it
	 * is and the server runs it without one.
	 */
	isBoundSession?: boolean;
}

/**
 * Returns why a send is blocked, or `null` when the message may proceed.
 * When a `SubmitBlock` is returned, the caller keeps the message in the composer
 * and (unless `notice` is null) shows the toast so the user knows what's missing.
 */
export function evaluateSubmitGuards(s: SubmitGuardInput): SubmitBlock | null {
	// Nothing typed — nothing to send, and no cue is needed (composer is empty).
	if (!s.hasPrompt) return { notice: null };

	if (s.isUploading) {
		return { notice: { message: 'Wait for the file upload to finish, then send.', tone: 'warning' } };
	}

	if (s.isDictating) {
		return { notice: DICTATING_NOTICE };
	}

	// The send button is disabled while a worktree is being created, but the
	// Enter-key path reaches handleSubmit directly. Without this the send would
	// fall through to the plain query path (no worktree_id) and run in the main
	// checkout — so we block and tell the user why.
	if (s.isCreatingWorktree) {
		return { notice: { message: 'Still creating the worktree — hang on a moment.', tone: 'info' } };
	}

	if (!s.hasProfile) {
		return s.hasAnyProfile
			? { notice: { message: 'Select an agent first.', tone: 'warning' } }
			: { notice: { message: 'No agents yet — create one to start chatting.', tone: 'warning' } };
	}
	// Only the code lane binds a repository. Chat and voice are projectless by
	// construction — a new compose starts with no project slice and
	// neither surface renders a picker — so demanding a project there refuses
	// every send with advice the user has no control to follow.
	// Only a NEW code chat can pick a project; refusing an open one sent the user
	// looking for a picker that is not there (found by the phone-composer journey).
	if (!s.hasProject && (s.mode ?? 'code') === 'code' && !s.isBoundSession) {
		return { notice: { message: 'Select a project first.', tone: 'warning' } };
	}

	return null;
}

/** Why a credential-gated composer control is disabled. */
export const NO_CREDENTIAL_REASON = 'Connect a provider in Settings first';

/** The slice of the server's agent gate the composer reads. */
export interface ComposerGate {
	ready: boolean;
	reason?: string | null;
	/** Newer servers: whether any agent provider can run. */
	any_provider_ready?: boolean;
}

/**
 * Whether the composer shows the gate's reason as a warning. Only for a
 * whole-app block: no provider ready at all. One provider
 * missing its credential (say Claude, when another provider works) is not a
 * reason to warn here. Servers that predate `any_provider_ready` fall back to
 * the "any credential" flag.
 */
export function gateBlocksComposer(gate: ComposerGate | null | undefined, anyCredential: boolean): boolean {
	if (!gate || gate.ready || !gate.reason) return false;
	return typeof gate.any_provider_ready === 'boolean' ? !gate.any_provider_ready : !anyCredential;
}

/** What the send button's disabled state depends on. */
export interface SendButtonInput {
	hasContent: boolean;
	hasCredential: boolean;
	isUploading: boolean;
	isRecording: boolean;
	isTranscribing: boolean;
	/** The send will create a branch/worktree from the message. */
	autoBranch?: boolean;
	/** A new chat with no agent chosen: why Send waits (see `agentRequirement`). */
	agentNeeded?: string | null;
}

/**
 * The send button's disabled state and the tooltip that names the actual
 * blocker, in the order the user can fix them. A disabled button must never
 * read "Send message".
 */
export function sendButtonState(s: SendButtonInput): { disabled: boolean; title: string } {
	if (!s.hasCredential) return { disabled: true, title: NO_CREDENTIAL_REASON };
	if (s.isUploading) return { disabled: true, title: 'Uploading files...' };
	if (s.isRecording) return { disabled: true, title: 'Recording...' };
	if (s.isTranscribing) return { disabled: true, title: 'Transcribing...' };
	if (s.agentNeeded) return { disabled: true, title: s.agentNeeded };
	if (!s.hasContent) return { disabled: true, title: 'Type a message to send' };
	return { disabled: false, title: s.autoBranch ? 'Branch will be auto-created from your message' : 'Send message' };
}

/** What `agentRequirement` reads. */
export interface AgentRequirementInput {
	/** An agent is chosen (or an open chat keeps its own while it loads). */
	hasProfile: boolean;
	/** The agents this device knows, once loaded. */
	profileCount: number;
	profilesLoaded: boolean;
	/** The composer is bound to an existing chat, which keeps its own agent. */
	isBoundSession: boolean;
}

/**
 * Why a new chat cannot send yet for want of an agent, said beside the agent
 * control before Send rather than as a toast after it (product review
 * 2026-12-02). With exactly one agent the composer picks it, so this names
 * the cases a person has to act on: several agents and none chosen, or none
 * at all.
 */
export function agentRequirement(s: AgentRequirementInput): string | null {
	if (s.hasProfile || s.isBoundSession || !s.profilesLoaded) return null;
	if (s.profileCount === 0) return 'Create an agent to start';
	if (s.profileCount > 1) return 'Choose an agent to send';
	return null;
}

/**
 * The lane whose project rules a composer follows: the session's own mode,
 * with a row that predates modes read as a code session.
 *
 * `projectlessSubagent`: the open chat is a subagent's own (a Task or Swarm
 * child) and has no project. Since the owner's no-project chat runs as a code
 * session (#644), its workers are stored with no mode, which reads as code
 * here. There is no project to pick in a subagent's chat, so it follows its
 * no-project parent's chat-lane rules: sending and attaching must not ask for
 * a project, or the owner cannot message the subagent at all.
 */
export function projectRulesLane(mode: SessionMode | undefined, projectlessSubagent = false): SessionMode {
	if (projectlessSubagent && mode !== 'voice') return 'chat';
	return mode ?? 'code';
}
