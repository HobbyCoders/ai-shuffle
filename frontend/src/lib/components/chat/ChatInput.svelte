<script lang="ts" module>
	/** Each chat's composer caret/selection, kept with its draft across chat
	 *  switches and composer remounts (#864). Editor positions, this page only. */
	const composerSelections = new Map<string | null, { from: number; to: number }>();

	// The navigation count of the last send from New chat, or null when the last
	// send was to an existing chat: the session that send creates is adopted by
	// New chat, which is not leaving it (switch effect below). Kept here, as the
	// page may be left and opened again before that session exists.
	let newChatSendNavigation: number | null = null;
</script>

<script lang="ts">
	import type { ComposerSetupState, ComposerSheetKind, ComposerTasksState, ComposerUsageState, TerminalToggle } from './composer-shell';
	import { noteSend } from './send-flight';
	/**
	 * ChatInput - the split-chips composer (mockup: docs/design/composer-split-chips.mockup.html).
	 *
	 * Two stacked parts, top to bottom:
	 *   1. The box — a raised filled surface. The Tiptap editor (with the
	 *      @/slash autocomplete panels) across the top; under it attach, the
	 *      ControlsDock's text controls and the circles on the right: dictate,
	 *      then one slot that shows Talk while there is nothing to send and Send
	 *      once there is (a spinner while a worktree is created), then Stop while
	 *      work runs.
	 *   2. The context row under the box. ContextPillBar's chips (agent / runner /
	 *      repository / branch / worktree) in a chat; NewSessionSentence's
	 *      controls on a new session (`newSession`).
	 *
	 * The phone has a status line (phone/ComposerLine.svelte) over a slim box:
	 * attach, the tool button, the text, the mic and one circle. The text gets lines of
	 * its own above the buttons once it no longer fits between them
	 * (phone/phone-composer.css). A new chat is written on the page itself, with
	 * no box: the same editor, set large (phone/NewChatStart.svelte).
	 *
	 * Delegates voice recording to VoiceRecorder, calls to VoiceCallButton,
	 * controls to ControlsDock, and drag-and-drop to the inline overlay.
	 */
	import { tick, onDestroy, onMount, untrack } from 'svelte';
	import { get } from 'svelte/store';
	import { activeSession } from '$lib/stores/active-session';
	import { subagentChats } from '$lib/stores/subagent-chats';
	import { registerReloadBlocker } from '$lib/services/app-update';
	import { pendingHandoff, handoffPlaceholder } from './pending-handoff';
	import { handoffPending } from '$lib/stores/handoff-pending';
	import { chatPreferences } from '$lib/stores/chatPreferences.svelte';
	import { composerSuggestion, suggestionKey, hasComposerDraft } from '$lib/stores/session/composer-suggestion';
	import { persistVoiceContext, voiceContextFor } from '$lib/services/voiceExecutionContext';
	import { attachComposerDictation, detachComposerDictation, startComposerDictation } from '$lib/services/composerDictation';
	import { clearError as clearSttError, globalSttAudio } from '$lib/services/globalStt';
	import { flushPendingDraft, holdPendingDraft, readDraft, releasePendingDraft, writeDraft } from '$lib/stores/session/draft-persistence';
	import { appendToChatDraft, hasUnfinishedRestores, sentRowIdsOnScreen, takeUnfinishedRestores } from '$lib/stores/session/restored-draft';
	import type { JSONContent } from '@tiptap/core';
	import { rewoundWordsKeptApart } from '$lib/stores/session/rewound-words';
	import { trackSend } from '$lib/stores/session/message-sender';
	import { dropPendingSend, notePendingSend, takePendingSends } from '$lib/stores/session/pending-send-note';
	import { promptStash } from '$lib/stores/session/prompt-stash';
	import { promptHistory, createPromptRecall } from '$lib/stores/session/prompt-recall';
	import { pastedTextFile } from './tiptap/large-paste';
	import { joinDrafts, restoreMessageDocument } from './tiptap/serialization';
	import { captureDestination, keepRefusedSend, onDraftChanged, movedAwayFrom, putBackUnsent, retirePutBack, SEND_MOVED_MESSAGE, stillAtDestination, type SendDestination } from './send-destination';
	import type { SendReservation } from '$lib/stores/session/send-order';
	import { KEPT_UNSENT_MESSAGE, keptWords, pendingQueue } from '$lib/stores/session/pending-queue';
	import { composerInsert, completeComposerInsert } from '$lib/stores/composer-insert';
	import PromptStashMenu from './PromptStashMenu.svelte';
	import { sessionOwnerEpoch } from '$lib/stores/session-owner';
	import { getInitGeneration, tabRestoreTarget } from '$lib/stores/session/session-init';
	import { appData, clusterProjects, profiles, profilesLoaded, projects, sessions } from '$lib/stores/app-data.svelte';
	import { agentProjectOnThisWorker, openChatStoredProjectId } from '$lib/stores/session/session-project';
	import { newChatSetup, newChatSetupNeed, type NewChatSetupNeed } from '$lib/stores/project-setup';
	import { hasStoppableWork } from './stoppable-work';
	import { agentGate, anyCredential } from '$lib/stores/auth.svelte';
	import { git } from '$lib/stores/git.svelte';

	import { api, getErrorMessage, type FileUploadResponse } from '$lib/api/client';
	import { getCacheState, type CacheState } from '$lib/api/limit-resume';
	import LimitResumeBanner from './LimitResumeBanner.svelte';
	import { isAdmin } from '$lib/stores/auth.svelte';
	import { acknowledge, acknowledgedTokens, coldSendText, shouldWarn } from './cold-send';
	import { notify, type NotificationSeverity } from '$lib/stores/notifications';
	import { agentRequirement, DICTATING_NOTICE, evaluateSubmitGuards, gateBlocksComposer, projectRulesLane, sendButtonState, NO_CREDENTIAL_REASON } from './submit-guards';
	import { attachmentBlockReason, composerUploadTarget, UPLOAD_CHAT_CHANGED, UPLOAD_OWNER_UNKNOWN } from './attach-disable';
	// Collapse / sheet behaviour is the mobile app's; the web build
	// gets the desktop no-op defaults (see composer-shell.ts).
	import { composerShell } from './composer-shell';
	import { phoneLayout } from './phone/phone-layout.svelte';
	import ComposerLine from './phone/ComposerLine.svelte';
	import ComposerPanel from './phone/ComposerPanel.svelte';
	import ComposerToolButton from './phone/ComposerToolButton.svelte';
	import NewChatStart from './phone/NewChatStart.svelte';
	import { stepProject } from './phone/new-chat-projects.svelte';
	import ProjectNames from './phone/ProjectNames.svelte';
	import { projectSwipe, writtenLarge } from './phone/context-line';
	import { flyFirstMessage, followCard, turnSign } from './phone/card-motion';
	import { followMenuRoom } from './phone/menu-room';
	import { play } from '$lib/motion/move';
	import { springs } from '$lib/motion/spring';
	import { draftIsGitRepo } from './contextPills';
	import './phone/phone-composer.css';
	import { platform } from '$lib/stores/platform.svelte';
	import Banner from '$lib/components/Banner.svelte';
	import CommandAutocomplete from '$lib/components/CommandAutocomplete.svelte';
	import FileAutocomplete, { type FileItem } from '$lib/components/FileAutocomplete.svelte';
	import { notesGoAsReferences } from './runs-elsewhere';
	import { UI_MOUNT } from '$lib/utils/ui-signature';
	import TiptapEditor from './TiptapEditor.svelte';
	import type { Editor } from '@tiptap/core';
	import VoiceRecorder from './VoiceRecorder.svelte';
	import VoiceAura from '$lib/components/voice/VoiceAura.svelte';
	import { levelFromBands } from '$lib/components/voice/voice-aura';
	import VoiceCallButton from './VoiceCallButton.svelte';
	import StopButton from './StopButton.svelte';
	import ControlsDock from './ControlsDock.svelte';
	import ContextPillBar from './ContextPillBar.svelte';
	import NewSessionSentence from '$lib/components/layout/NewSessionSentence.svelte';
	import { ArrowUp, Paperclip, Plus } from 'lucide-svelte';
	import { ARRIVAL_GUARD_MS, composerCircles, createArrivalGuard, createPressTracker, phoneRow, phoneSeats, phoneTextBeside, type RowButton } from './composer-wrap';
	import { hasAtMention, findLastAtMentionIndex, extractAtMentionQuery, extractFileChips, isUploadChip } from './tiptap/serialization';

	interface Command {
		name: string;
		display: string;
		description: string;
		argument_hint?: string;
		type: 'custom' | 'interactive' | 'sdk_builtin' | 'plugin' | 'skill';
		source?: string;
		namespace?: string;
	}

	interface Props {
		compact?: boolean;
		onBrowserToggle?: () => void;
		onBrowserPreload?: () => void;
		browserOpen?: boolean;
		terminal?: TerminalToggle;
		/**
		 * The new-session screen: the hero above names the agent and says
		 * where the session runs ("Runs on … in … on … in …"), so the chip row
		 * above the box would repeat it and steps aside. The placeholder
		 * addresses the agent by name.
		 */
		newSession?: boolean;
	}

	let { compact = false, onBrowserToggle, onBrowserPreload, browserOpen = false, terminal, newSession = false }: Props = $props();
	// ChatView remounts the editor when its account changes. Teardown and
	// already queued callbacks must not write the previous account's text.
	const ownerEpoch = sessionOwnerEpoch();
	const ownsComposer = () => ownerEpoch === sessionOwnerEpoch();

	// The lane this composer belongs to. `$activeSession.mode` — not the
	// sidepanel's `appMode` — is the authority: it is the session's own mode
	// once one is open, and only falls back to the sidepanel's pick on a fresh
	// compose screen.
	const composerMode = $derived($activeSession.mode);
	// Which lane's project rules apply. A subagent's chat without a project
	// follows its no-project parent's chat lane (see projectRulesLane).
	const projectlessSubagent = $derived(
		!!$activeSession.sessionId && $subagentChats.has($activeSession.sessionId)
			&& !$activeSession.project && !$activeSession.projectV2Id
	);
	const projectLane = $derived(projectRulesLane(composerMode, projectlessSubagent));
	// A chat on another worker may carry only the shared project id. Its @ list
	// is asked for by session, so the worker running the chat answers.
	const mentionProjectId = $derived(
		$activeSession.project || ($activeSession.sessionId ? $activeSession.projectV2Id : '') || undefined
	);
	const mentionsAvailable = $derived(!!mentionProjectId);
	// Project agents are this worker's own (#1659: never by the legacy id of a
	// chat another worker runs). The stored id comes from the open chat's own
	// record when the sidebar list lacks it (#1725).
	const subagentProjectId = $derived(agentProjectOnThisWorker(
		$activeSession,
		openChatStoredProjectId($sessions, $activeSession),
		$projects,
		$clusterProjects
	));
	let mentionAwaitingProject: string | null = null;
	const mentionWorktreeId = $derived(
		$activeSession.worktreeIntent === 'worktree' && !$activeSession.isRemote
			? $activeSession.worktreeId ?? undefined : undefined
	);
	// Remote runtime summaries are display/control truth, not transcript streaming
	// state. A parked turn can also retain background work that Stop must reach.
	const stoppableWork = $derived(hasStoppableWork(
		$activeSession,
		$sessions.find(session => session.id === $activeSession.sessionId)
	));
	const commandSettingsKey = $derived.by(() => {
		const config = $profiles.find(profile => profile.id === $activeSession.profile)?.config;
		return JSON.stringify([config?.setting_sources ?? null, config?.cwd ?? null, config?.provider ?? null, config?.model ?? null]);
	});

	$effect(() => {
		const state = $activeSession;
		if (!ownsComposer()) return;
		if (state.mode !== 'voice' || !state.sessionId || state.isRestoringSession) return;
		const owner = state.sessionId;
		void persistVoiceContext(owner, voiceContextFor(state)).catch(() => {
			if (get(activeSession).sessionId === owner) {
				notify('Could not save voice execution settings. Try again before requesting work.', { severity: 'error' });
			}
		});
	});

	// The invitation has to match the lane. Code mode dispatches work against a
	// repository; chat and voice are plain conversations with nothing to point
	// work at, so promising "a task" there would be a lie.
	// A queued move (#1819) holds new messages until it runs: say so.
	const moveWait = $derived.by(() => {
		const row = $sessions.find((session) => session.id === $activeSession.sessionId);
		return handoffPlaceholder(pendingHandoff($activeSession.messages, row ? { deviceId: row.owner_device_id, deviceName: row.device_name } : null, $activeSession.sessionId, $activeSession.sessionId ? $handoffPending[$activeSession.sessionId] : null));
	});
	const agentName = $derived($profiles.find(profile => profile.id === $activeSession.profile)?.name?.trim() || null);
	// Dictation in this composer (bound from VoiceRecorder), and its aura.
	let isRecording = $state(false);
	let isTranscribing = $state(false);
	const auraMode = $derived(isRecording ? 'listening' : isTranscribing ? 'thinking' : 'off');

	// The longer line does not fit a phone's field, and a cut-off hint reads as a
	// bug. Below 480px every lane says the short one, on both phone shells.
	// One line everywhere; only a real waiting message speaks over it.
	// While dictating, it says what the microphone is doing.
	const composerPlaceholder = $derived(isRecording ? 'Listening…' : isTranscribing ? 'Transcribing…' : moveWait ?? 'Ask anything');

	// Voice passes local file references to its worker rather than uploading
	// binary data to the Realtime text channel.
	const attachSupported = true;

	// Resolve the draft to seed the composer with. The in-memory store draft is
	// authoritative, but it's wiped by a full page reload (e.g. a PWA update), so
	// fall back to the per-tab sessionStorage mirror when the store is empty.
	// Boot already knows the tab/link target before its async store adoption.
	// Seed the mounted editor with that chat's draft, never the new-chat slot.
	const composerBootSessionId = $activeSession.sessionId ?? tabRestoreTarget()?.sessionId ?? null;
	function resolveInitialDraft(): string {
		// A composer this one replaces may still hold text inside its draft
		// debounce; Svelte can mount the replacement before the old one's
		// onDestroy saves it, so save it now or this editor opens empty (#811).
		flushPendingDraft();
		const state = get(activeSession);
		if (state.sessionId === composerBootSessionId && state.draft) return state.draft;
		return readDraft(composerBootSessionId) || '';
	}

	// Input state - use draft for persistence across session switches
	const initialComposerDraft = resolveInitialDraft();
	let inputValue = $state(initialComposerDraft);
	let plainTextValue = $state(''); // Plain text without chip serialization, for autocomplete
	let uploadedFiles = $state<FileUploadResponse[]>([]);
	const hasMessageContent = $derived(hasComposerDraft(inputValue) || uploadedFiles.length > 0);
	let draftSaveTimeout: ReturnType<typeof setTimeout> | null = null;
	// Flag to prevent onDestroy from overwriting draft after we've already cleared it.
	// Using plain variable (not $state) to avoid reactivity issues with onDestroy capture.
	let messageSent = false;
	// A new chat's remembered project and branch resolve against the project
	// catalog. A send before it answers is held with the text in place (#1636).
	let heldForCatalog = $state(false);
	// After a hold that ended without a usable catalog, the next send is the
	// user's answer and goes out as composed.
	let catalogHoldWaived = false;
	const CATALOG_HOLD_MS = 10_000;
	// A new chat on a worker that lacks the picked project: Send reads "Set up
	// & send", and a send sets the project up there first with the text held
	// in place, then goes out on its own. A failure keeps the draft; the reason
	// shows in the new-session callout (NewChatSetupCallout).
	const setupNeed = $derived(newSession ? $newChatSetupNeed : null);
	const heldForSetup = $derived(newSession && $newChatSetup.phase === 'running');

	// Before a send into a large chat whose provider cache went cold: say what
	// it costs and offer to compact first (#1831). The check is bounded so a
	// slow answer never holds a send.
	let coldNotice = $state<{ sessionId: string; tokens: number; text: string } | null>(null);
	let coldCheckWaived = false;
	let compacting = $state(false);
	const COLD_CHECK_MS = 1500;
	$effect(() => {
		if (coldNotice && coldNotice.sessionId !== $activeSession.sessionId) coldNotice = null;
	});

	async function coldSendBlocks(sessionId: string): Promise<boolean> {
		if (coldCheckWaived) {
			coldCheckWaived = false;
			return false;
		}
		let state: CacheState | null = null;
		let timer: ReturnType<typeof setTimeout> | undefined;
		try {
			state = await Promise.race([
				getCacheState(sessionId),
				new Promise<null>((resolve) => { timer = setTimeout(() => resolve(null), COLD_CHECK_MS); }),
			]);
		} catch {
			return false;
		} finally {
			clearTimeout(timer);
		}
		if (!state || !shouldWarn(state, acknowledgedTokens(sessionId))) return false;
		const text = coldSendText(state);
		if (!text || !ownsComposer() || get(activeSession).sessionId !== sessionId) return false;
		coldNotice = { sessionId, tokens: state.context_tokens ?? 0, text };
		return true;
	}

	function sendAnyway() {
		const notice = coldNotice;
		if (!notice || compacting) return;
		acknowledge(notice.sessionId, notice.tokens);
		coldNotice = null;
		coldCheckWaived = true;
		handleSubmit();
	}

	async function compactFirst() {
		const notice = coldNotice;
		if (!notice || compacting) return;
		compacting = true;
		try {
			// The server owns both turns, so closing the tab cannot lose the
			// follow-up. Reuse normal send clearing and failure restoration.
			await handleSubmit(true);
		} finally {
			compacting = false;
		}
	}
	// The child editor can be destroyed before this composer's onDestroy.
	// Keep its final document, not the lossy message-text serialization.
	let teardownDraft: string | null = null;
	// Get the draft value as JSON string (preserves file chips)
	function getDraftJSON(): string {
		const json = editorRef?.getJSON();
		if (!json) return teardownDraft ?? inputValue;
		return JSON.stringify(json);
	}

	// Helper to save draft immediately (used on unmount and on send)
	function saveDraftImmediately(value?: string) {
		if (!ownsComposer()) return;
		const state = get(activeSession);
		// A linked editor owns its chat before the store adopts it. Persist that
		// owner's edits, but leave the unrelated New Chat store/slot alone.
		const bootRestoring = state.sessionId === null && state.isRestoringSession
			&& prevSessionId !== null && prevSessionId === composerBootSessionId;
		if (state.sessionId !== prevSessionId && !bootRestoring) return;
		if (draftSaveTimeout) {
			clearTimeout(draftSaveTimeout);
			draftSaveTimeout = null;
		}
		const val = value ?? getDraftJSON();
		if (bootRestoring) activeSession.saveDraftForSession(prevSessionId, val);
		else if (val !== state.draft) activeSession.setDraft(val);
		// New Chat's slot may hold an unrelated draft by now. Only a New Chat that
		// becomes a chat empties it (below).
		writeDraft(prevSessionId, val, { preserveNewChat: true });
	}

	// Save draft to store when input changes (debounced)
	// Captures session ID to prevent writing stale drafts to the wrong session after switch
	$effect(() => {
		// Track inputValue for reactivity (triggers on any text change)
		const _trigger = inputValue;
		const capturedSessionId = $activeSession.sessionId;
		const capturedEditorOwner = prevSessionId;

		// Debounce draft saves to avoid excessive updates
		if (draftSaveTimeout) {
			clearTimeout(draftSaveTimeout);
		}
		const save = () => {
			if (draftSaveTimeout) clearTimeout(draftSaveTimeout);
			draftSaveTimeout = null;
			releasePendingDraft(save);
			// Both identities must still match: boot may have a null store owner,
			// but navigation must never let an old callback save the new editor.
			if (get(activeSession).sessionId !== capturedSessionId || prevSessionId !== capturedEditorOwner) return;
			saveDraftImmediately();
		};
		draftSaveTimeout = setTimeout(save, 100);
		// A composer mounting in this one's place saves it first (#811).
		holdPendingDraft(save);

		// Clear the pending save on re-run/unmount so a stale timer can't fire
		// after the editor is torn down (or after a session switch).
		return () => {
			releasePendingDraft(save);
			if (draftSaveTimeout) {
				clearTimeout(draftSaveTimeout);
				draftSaveTimeout = null;
			}
		};
	});

	// Save draft immediately when component unmounts (critical for mode switches)
	// BUT skip if we just sent a message or a session switch happened - the draft
	// was already cleared and we don't want to overwrite it with stale text.
	// Check the store imperatively (get()) since $effects don't run during teardown.
	onDestroy(() => {
		detachComposerDictation(editorRef?.getEditor());
		if (!ownsComposer()) return;
		if (messageSent) return;
		saveDraftImmediately();
	});
	// A remounted composer (a chat archived and restored, a layout change)
	// puts back the caret its chat had, once the editor is bound (#864).
	let mountSelectionRestored = false;
	$effect(() => {
		if (mountSelectionRestored || !editorRef?.getEditor()) return;
		mountSelectionRestored = true;
		if (get(activeSession).sessionId === prevSessionId) restoreComposerSelection(prevSessionId, initialComposerDraft);
	});
	/** The editor is going away: keep its caret with the chat whose draft it holds. */
	function beforeEditorDestroy(editor: Editor) {
		detachComposerDictation(editor);
		if (!ownsComposer()) return;
		rememberComposerSelection(prevSessionId, editor);
		teardownDraft = JSON.stringify(editor.getJSON());
	}
	/** Keep a chat's caret with its draft; an empty composer (sent or cleared)
	 *  forgets it so a later draft never gets a stale offset. Not gated on
	 *  messageSent, which stays set after a send while this composer lives. */
	function rememberComposerSelection(sessionId: string | null, editor: Editor | null | undefined) {
		if (!editor || editor.isEmpty) { composerSelections.delete(sessionId); return; }
		const { from, to } = editor.state.selection;
		composerSelections.set(sessionId, { from, to });
	}

	// Every accepted upload (picker, drop, large paste) counts until it settles:
	// Send stays blocked until the last one has, so no result can arrive after
	// the message it belonged with went (#1659).
	let uploadsPending = $state(0);
	const isUploading = $derived(uploadsPending > 0);

	// An update never reloads the page over what this composer holds outside
	// its draft text (app-update.ts): attachments (an Android file chooser
	// hides the page) or an upload or dictation in progress. A send whose
	// draft is already cleared is guarded by the message sender itself, so
	// the guard outlives this composer (#711).
	onMount(() => registerReloadBlocker(() => {
		if (isUploading || uploadedFiles.length) return 'composer-attachments';
		if (isRecording || isTranscribing) return 'composer-dictation';
		return null;
	}));
	// A new chat with exactly one agent uses it; with several and none chosen,
	// Send waits and the row says why (NewSessionSentence), not a toast after.
	// A pick the refreshed list no longer holds (deleted in another tab) is
	// cleared, so Send never carries a dead agent ID.
	$effect(() => {
		if ($profilesLoaded && !$activeSession.sessionId) activeSession.reconcileDraftAgent($profiles);
	});
	const agentNeeded = $derived(agentRequirement({
		hasProfile: !!$activeSession.profile,
		profileCount: $profiles.length,
		profilesLoaded: $profilesLoaded,
		isBoundSession: !!$activeSession.sessionId
	}));
	const availableSendState = $derived(sendButtonState({
		hasContent: hasMessageContent,
		hasCredential: $anyCredential,
		isUploading,
		isRecording,
		isTranscribing,
		autoBranch: $activeSession.worktreeIntent === 'worktree' && !$activeSession.worktreeId,
		agentNeeded
	}));
	const sendState = $derived(compacting
		? { ...availableSendState, disabled: true, title: 'Starting compaction…' }
		: availableSendState);
	let editorRef = $state<TiptapEditor | null>(null);
	let prevSessionId = $state(composerBootSessionId);

	// Subscribe synchronously: effects may coalesce a short live→idle transition.
	onMount(() => {
		let session = get(activeSession);
		let enabled = chatPreferences.current.suggestNextResponse;
		const observe = () => composerSuggestion.observe({
			sessionId: session.sessionId, mode: session.mode, enabled,
			turnId: session.liveTurnId, streaming: session.isStreaming,
			blocked: hasComposerDraft(session.draft) || !!session.error,
			connected: session.wsConnected
		});
		const stopSession = activeSession.subscribe(value => { session = value; observe(); });
		const stopPrefs = chatPreferences.subscribe(value => { enabled = value.suggestNextResponse; observe(); });
		return () => { stopSession(); stopPrefs(); composerSuggestion.detach(); };
	});
	$effect(() => {
		if (hasComposerDraft(inputValue) || uploadedFiles.length || isUploading) composerSuggestion.invalidate();
	});
	const ghostReply = $derived($composerSuggestion && auraMode === 'off' && !hasComposerDraft(inputValue) && !uploadedFiles.length &&
		!isUploading && !$activeSession.isStreaming && $chatPreferences.suggestNextResponse ? $composerSuggestion : '');
	function acceptSuggestion() {
		if (!ghostReply || !editorRef) return;
		const text = composerSuggestion.accept();
		if (text) { editorRef.setPlainText(text); editorRef.focus(); }
	}

	/** Put back the caret or selection this chat's draft had when it was left
	 *  (#864); a selection past the end of a changed draft is clamped. */
	function restoreComposerSelection(sessionId: string | null, draft: string) {
		const saved = composerSelections.get(sessionId);
		const editor = editorRef?.getEditor();
		if (!saved || !editor || !hasComposerDraft(draft)) return;
		const end = editor.state.doc.content.size;
		editor.commands.setTextSelection({ from: Math.min(saved.from, end), to: Math.min(saved.to, end) });
	}

	// Sync editor content when session changes (ChatInput is NOT keyed by sessionId).
	// Because this single component is reused across sessions, it is solely
	// responsible for moving draft text between the editor and the correct
	// session — getting this wrong is what made text "leak" between sessions.
	$effect(() => {
		const newSessionId = $activeSession.sessionId;
		if (!ownsComposer()) return;
		// Adoption is not a navigation away from the draft we already painted.
		if (!newSessionId && $activeSession.isRestoringSession && prevSessionId === composerBootSessionId) return;
		if (newSessionId !== prevSessionId && editorRef && prevSessionId === null
			&& newChatSendNavigation === getInitGeneration()) {
			// New chat taking the id its own send created, with no navigation since,
			// is not a leave: what was typed after Send stays in the editor (caret
			// included) and becomes the adopted chat's draft, moved out of the New
			// chat slot the send emptied (#1361). A dictation in it moves by itself.
			// That chat is this compose's now: a paste or attachment started on the
			// New chat lands there too (originChat), even after leaving it.
			if (newSessionId) composeAdoptions.set(getInitGeneration(), newSessionId);
			prevSessionId = newSessionId;
			saveDraftImmediately();
			writeDraft(null, '');
		} else if (newSessionId !== prevSessionId) {
			// Move capture off the shared editor before replacing its document.
			detachComposerDictation(editorRef?.getEditor());
			// Persist the LEAVING session's draft from the live editor before we
			// overwrite it. Reading the editor directly (not the debounced store
			// draft) guarantees the text follows the session it was typed in,
			// even when the switch happens within the debounce window.
			// One rule, before and after a send alike: what the user leaves in the
			// composer, empty included, is the leaving chat's draft. Send cleared
			// the editor at once, so it can only hold what was typed or deleted
			// since. A send held for this chat puts its words back in front of
			// this draft later (send-destination.ts), so nothing here overwrites
			// that. The one exception, New chat adopting its own send's chat, is
			// handled above. New chat and every chat switch move the navigation
			// count on, so leaving New chat for another chat is always saved,
			// whatever was sent elsewhere (PR #1212 review S2, S4, S5).
			const leavingDraft = editorRef ? getDraftJSON() : '';
			if (editorRef) {
				activeSession.saveDraftForSession(prevSessionId, leavingDraft);
				// Keep the persisted mirror aligned with the ephemeral cache so the
				// leaving session's draft also survives a reload.
				writeDraft(prevSessionId, leavingDraft, { preserveNewChat: true });
			}
			// The caret and selection go with the draft (#864).
			rememberComposerSelection(prevSessionId, editorRef?.getEditor());
			const leavingNewChat = prevSessionId === null;
			prevSessionId = newSessionId;
			recall.reset();
			stashOpen = false;
			// Prefer the in-memory draft; fall back to the sessionStorage mirror
			// (populated across reloads) when the cache has nothing.
			const newDraft = $activeSession.draft || readDraft(newSessionId) || '';
			// New chat became this chat without a send (a call, say) and its words
			// came along, or it had none: nothing of it stays behind.
			if (leavingNewChat && (leavingDraft === newDraft || !hasComposerDraft(leavingDraft))) writeDraft(null, '');
			inputValue = newDraft;
			plainTextValue = '';
			editorRef?.setContent(newDraft);
			restoreComposerSelection(newSessionId, newDraft);
		}
		attachComposerDictation(editorRef?.getEditor(), newSessionId);
	});

	// Restore a removed user prompt back into the editor so the user can edit or
	// resend it. Set by a successful rewind that truncated away the target
	// user message, and by unsending a pending
	// message. An empty editor takes the prompt as is; text the user already
	// typed is kept and the recovered prompt is appended, so neither is lost.
	// Either way clear the pending prompt so it fires exactly once.
	$effect(() => {
		const pending = $activeSession.pendingRestorePrompt;
		if (!ownsComposer()) return;
		const paths = $activeSession.pendingRestoreUploadPaths ?? [];
		if (!pending && paths.length === 0) return;
		const current = (editorRef?.getMessage() ?? inputValue ?? '').trim();
		const restored = JSON.stringify(restoreMessageDocument(pending ?? '', paths, $activeSession.pendingRestoreUploadReferences));
		addToComposerDraft(current.length === 0 ? restored : joinDrafts(getDraftJSON(), restored));
		recall.reset();
		tick().then(() => editorRef?.focus());
		activeSession.clearPendingRestorePrompt();
	});

	// Words kept for New chat (pending-queue.ts) come in here, and only here, in
	// send order in front of what was typed. The user may be busy elsewhere by then,
	// so only a refusal of this page's own send gets the caret, never from a field.
	$effect(() => {
		void $keptWords;
		if ($activeSession.sessionId || prevSessionId || !editorRef?.getEditor() || !ownsComposer()) return;
		const words = activeSession.collectKeptWords();
		if (!words.length) return;
		addToComposerDraft(words.reduce((draft, { doc, at }) => putBackUnsent({ chat: null, order: at }, doc, draft), getDraftJSON()));
		recall.reset();
		if (newChatSendNavigation === getInitGeneration() && document.activeElement === document.body) tick().then(() => editorRef?.focus());
	});

	// A restore cut off by a reload: once this chat's history is in, a row the
	// server dropped hands its words back. It may have been the chat's only row,
	// so an empty history counts, and this lives here because an empty chat shows
	// no transcript. Checked once per opening: a row its own restore is removing
	// right now is left to that restore.
	let unfinishedRestoresCheckedFor: string | null = null;
	let wholeChatAskedFor: string | null = null;
	$effect(() => {
		const { sessionId, messages, isLoadingSession, isRestoringSession, error, wsReconnectRequired, historyStall, historyPartial } = $activeSession;
		if (sessionId !== wholeChatAskedFor) wholeChatAskedFor = null;
		if (sessionId === unfinishedRestoresCheckedFor) return;
		unfinishedRestoresCheckedFor = null;
		if (!sessionId || !editorRef || !ownsComposer() || isLoadingSession || isRestoringSession || error || wsReconnectRequired || historyStall) return;
		// A long chat opens without its older rows, so a row missing here may still
		// be in the chat. Only the whole history can say it is gone; if that cannot
		// be loaded, the words stay noted for a later opening.
		if (historyPartial && hasUnfinishedRestores(sessionId)) {
			if (!wholeChatAskedFor) void activeSession.loadFullHistory();
			wholeChatAskedFor = sessionId;
			return;
		}
		unfinishedRestoresCheckedFor = sessionId;
		// What the owner had in the composer before anything is recovered: a
		// rewind's words stay apart from words typed since its confirm (#1083).
		const draftBeforeRecovery = getDraftJSON();
		// Not-sent rows by their id; sent prompts by their durable id (#1083).
		const onScreen = new Set([
			...messages.map((m) => m.metadata?.not_sent_id).filter((id): id is string => typeof id === 'string'),
			...sentRowIdsOnScreen(messages),
		]);
		// A send still waiting for the cold-cache check when the page went away
		// (pending-send-note.ts) comes back in front of the chat's draft.
		const pending = takePendingSends(sessionId);
		if (hasComposerDraft(pending)) {
			const current = getDraftJSON();
			addToComposerDraft(hasComposerDraft(current) ? joinDrafts(pending, current) : pending);
		}
		const notes = takeUnfinishedRestores(sessionId, onScreen)
			.filter((n) => !rewoundWordsKeptApart(sessionId, n.composerAtConfirm, n.prompt, n.uploadPaths, draftBeforeRecovery, n.uploadReferences));
		if (notes.length === 0) return;
		activeSession.setPendingRestorePrompt(notes.map((n) => n.prompt).filter(Boolean).join('\n\n'), notes.flatMap((n) => n.uploadPaths), notes.flatMap((n) => n.uploadReferences ?? []));
	});

	// Text handed over from another surface (the terminal's "Send selection to
	// chat") goes at the end of this chat's draft. Never sent: the user adds a
	// question and sends it. On a phone the terminal covers the chat, so focus
	// stays where it is instead of raising the keyboard behind it.
	$effect(() => {
		const insert = $composerInsert;
		// Wait for the editor: a request taken before it exists would be lost.
		if (!insert || !editorRef || !ownsComposer() || insert.sessionId !== $activeSession.sessionId) return;
		const block = JSON.stringify(restoreMessageDocument(insert.text));
		const current = getDraftJSON();
		addToComposerDraft(hasComposerDraft(current) ? joinDrafts(current, block) : block);
		recall.reset();
		completeComposerInsert(insert);
		if (!isMobileComposerViewport()) tick().then(() => editorRef?.focus());
	});

	/** Replace the composer's content and persist it at once. */
	function setComposerDraft(draft: string) {
		editorRef?.setContent(draft);
		composerDraftSet(draft);
	}

	/** The same for a draft that keeps what the composer holds and adds to it. */
	function addToComposerDraft(draft: string) {
		editorRef?.addToContent(draft);
		composerDraftSet(draft);
	}

	function composerDraftSet(draft: string) {
		inputValue = editorRef?.getMessage() ?? draft;
		plainTextValue = editorRef?.getText() ?? '';
		saveDraftImmediately(draft);
	}

	// ── Prompt recall (ArrowUp in an empty composer) ──────────────────────────
	const recall = createPromptRecall();

	function composerIsEmpty(): boolean {
		return !hasComposerDraft(getDraftJSON()) && uploadedFiles.length === 0;
	}

	/** Step through earlier prompts; true when the key was used. */
	function recallPrompt(direction: 'up' | 'down'): boolean {
		const history = promptHistory(get(activeSession).messages);
		// Older prompts join the end of this newest-first list, so the cursor holds.
		const { olderHistory, sessionId } = get(activeSession);
		if (olderHistory && direction === 'up' && recall.atOldest(history)) {
			// Further presses would only show this prompt again: go on once, when
			// the older ones are in, unless another key came in between.
			const stillWanted = recall.wait();
			if (stillWanted) void activeSession.loadOlderPage().then((loaded) => {
				if (!stillWanted()) return;
				recall.stopWaiting();
				if (loaded && sessionId === get(activeSession).sessionId) recallPrompt('up');
			});
			return true;
		}
		if (olderHistory && composerIsEmpty()) void activeSession.loadOlderPage({ automatic: true });
		const step = recall.step(direction, history, composerIsEmpty());
		if (!step) return false;
		if (step.text) editorRef?.setPlainText(step.text);
		else editorRef?.clear();
		inputValue = editorRef?.getMessage() ?? step.text;
		plainTextValue = editorRef?.getText() ?? step.text;
		editorRef?.getEditor()?.commands.focus('end');
		return true;
	}

	// ── Prompt stash (Ctrl/Cmd+S) ─────────────────────────────────────────────
	let stashOpen = $state(false);

	function offerUndo(message: string, undo: () => void) {
		const id = notify.banner(message, {
			severity: 'info',
			persist: false,
			duration_ms: 6000,
			action: { label: 'Undo', onClick: () => { notify.dismissLive(id); undo(); } }
		});
	}

	/** Set the composer's draft aside. With nothing to stash, open the list. */
	function stashDraft() {
		const draft = getDraftJSON();
		if (!hasComposerDraft(draft)) {
			if ($promptStash.length) stashOpen = !stashOpen;
			else notify('Nothing to stash — type a prompt, then press Ctrl+S.', { severity: 'info' });
			return;
		}
		const pushed = promptStash.push(draft);
		if (!pushed) return;
		// Only clear the composer once the browser has kept the stash; otherwise
		// the composer is the only copy and a reload would lose it.
		if (!pushed.durable) {
			notifyStashFailed();
			return;
		}
		setComposerDraft('');
		recall.reset();
		composerSuggestion.invalidate();
		offerUndo('Prompt stashed', () => restoreStashed(pushed.entry.id));
	}

	/** A live banner where the success banner would be, so the refusal is seen at once. */
	function stashBannerError(message: string) {
		notify.banner(message, { severity: 'error', persist: false, duration_ms: 8000 });
	}

	function notifyStashFailed() {
		stashBannerError("Couldn't stash. Your draft is still here.");
	}

	/**
	 * Put a stashed prompt in the composer. Whatever the composer holds takes
	 * its place in the stash, and nothing changes if that save fails.
	 */
	function restoreStashed(id: string) {
		const entry = promptStash.find(id);
		if (!entry) return;
		const current = getDraftJSON();
		const swapped = hasComposerDraft(current);
		if (swapped) {
			// One write that swaps the entry for the draft, so a full stash
			// evicts nothing and a failed save changes nothing.
			if (!promptStash.swap(id, current)?.durable) {
				notifyStashFailed();
				return;
			}
		} else {
			// The entry is in hand; if its removal isn't saved it simply stays listed.
			promptStash.take(id);
		}
		setComposerDraft(entry.draft);
		recall.reset();
		stashOpen = false;
		tick().then(() => editorRef?.getEditor()?.commands.focus('end'));
		if (swapped) notify('Your previous draft was stashed.', { severity: 'info' });
	}

	function deleteStashed(id: string) {
		const entry = promptStash.find(id);
		if (!entry) return;
		if (!promptStash.take(id)) {
			stashBannerError("Couldn't delete the stashed prompt.");
			return;
		}
		offerUndo('Stashed prompt deleted', () => {
			if (!promptStash.putBack(entry)) stashBannerError("Couldn't put the stashed prompt back.");
		});
	}

	// ── Large paste → text attachment ─────────────────────────────────────────
	/** Take a large paste as a .txt attachment; false keeps it inline. */
	function handleLargePaste(text: string): boolean {
		if (!attachSupported || !$anyCredential || isUploading) return false;
		if (attachBlockNow()) return false;
		const file = pastedTextFile(text);
		// The paste belongs to this chat even if another one is open by the time
		// the upload settles (#1659).
		const origin = captureOrigin();
		uploadsPending += 1;
		errorMessage = '';
		uploadComposerFile(file, origin)
			.then(result => placeUploadedChip(origin, result))
			.catch((error: unknown) => {
				// Never lose the paste: fall back to inline, in the chat it was pasted into.
				placeInChat(origin, () => editorRef?.insertPlainText(text), restoreMessageDocument(text));
				if (!ownsComposer() || !originIsOpen(origin)) return;
				const err = error as { detail?: string };
				errorMessage = `Couldn't attach the pasted text (${err.detail || 'upload failed'}), so it was pasted inline.`;
			})
			.finally(() => { uploadsPending -= 1; });
		return true;
	}

	/** Why attaching is refused right now, if it is: the same decision an
	 *  upload gets (composerUploadTarget), including who runs the chat. */
	function attachBlockNow(): string | null {
		return attachmentBlockReason($activeSession.project, $activeSession.projectV2Id, projectLane, $activeSession.sessionId, $activeSession.isRemote);
	}

	let fileInputRef = $state<HTMLInputElement | null>(null);
	// The attach circle left of the editor. Why it cannot attach right now, if
	// it cannot: shown as its tooltip on desktop. On the phone a blocked attach
	// stays tappable so the tap can say why (triggerFileUpload).
	const attachBlock = $derived(attachBlockNow());
	const attachDisabled = $derived(!$anyCredential || isUploading || (!platform.isMobile && !!attachBlock));
	const attachTitle = $derived(!$anyCredential ? NO_CREDENTIAL_REASON : isUploading ? 'Uploading…' : (attachBlock ?? 'Attach files'));

	// Talk turns into Send: the slot right of dictate shows the Talk circle
	// while there is nothing to send and a call can start here, and Send once
	// there is. Stop follows it while work runs (composer-wrap.ts).
	let callAvailable = $state(false);
	// Sends that still hold the Send circle's seat (holdSendCircle).
	let sendCircleHolds = $state(0);
	const actionRow = $derived.by((): RowButton[] => {
		const now = {
			callAvailable,
			// A send just went from here: Send keeps its seat (holdSendCircle).
			// Its seat on the phone goes to Stop, so there it holds only until work starts.
			hasContent: hasMessageContent || (sendCircleHolds > 0 && !(phoneLayout.active && stoppableWork)),
			working: stoppableWork,
			busy: $activeSession.isCreatingWorktree || heldForCatalog || heldForSetup
		};
		return phoneLayout.active ? phoneRow(now) : ['mic', ...composerCircles(now)];
	});
	const circles = $derived(actionRow.filter((button) => button !== 'mic'));
	const showTalk = $derived(circles.includes('talk'));

	// A button that takes over a seat another button held ignores pointer
	// presses for a moment (#1632): when Stop, Talk or a held Send leaves, a tap
	// aimed at it must not start a call or dictation, or stop the turn on a
	// Stop that just took a spinner's place. Only seats count, never what moved
	// the row (composer-wrap.ts). Seats carry over only within one chat's
	// composer: on the desktop's start screen nothing is guarded but a double
	// click (the composer moves away as the chat opens), and another chat's
	// row is a new row.
	const arrivals = createArrivalGuard();
	/** When the person last typed: a draft that shows up without it came from dictation or an upload (a large paste is one). */
	let typedAt = -Infinity;
	let placed: { inChat: boolean; chat: string | null } | null = null;
	$effect(() => {
		const row = actionRow;
		const now = { inChat: compact, chat: $activeSession.sessionId };
		const newRow = !placed || placed.inChat !== now.inChat || placed.chat !== now.chat;
		placed = now;
		arrivals.update(phoneLayout.active ? phoneSeats(row) : row, !(compact || phoneLayout.active) || newRow, phoneLayout.active && performance.now() - typedAt < ARRIVAL_GUARD_MS);
	});
	const presses = createPressTracker<HTMLButtonElement>();
	const rowButtonAt = (target: EventTarget | null) =>
		((target as Element | null)?.closest?.('button') as HTMLButtonElement | null) ?? null;
	function rowButtonKind(button: HTMLButtonElement | null): RowButton | null {
		return button?.classList.contains('voice-btn') ? 'mic'
			: button?.classList.contains('call-circle') ? 'talk'
			: button?.classList.contains('stop-btn') ? 'stop'
			: phoneLayout.active && button?.classList.contains('send-btn') ? 'send' : null;
	}
	// Event times, clamped to now: a busy main thread that handles a press
	// late must not let it through.
	const eventTime = (event: Event) => {
		const now = performance.now();
		return event.timeStamp > 0 && event.timeStamp <= now ? event.timeStamp : now;
	};
	function notePress(event: PointerEvent) {
		presses.down(event.pointerId, eventTime(event), rowButtonAt(event.target));
	}
	function forgetPress(event: PointerEvent) {
		presses.cancel(event.pointerId);
	}
	// A press ends wherever its pointer comes up or is cancelled, on the row or
	// off it; leaving the page abandons every press, as does the row going.
	$effect(() => {
		const up = (event: PointerEvent) => presses.up(event.pointerId, eventTime(event));
		const clear = () => presses.clear();
		const hidden = () => { if (document.visibilityState === 'hidden') presses.clear(); };
		window.addEventListener('pointerup', up, true);
		window.addEventListener('pointercancel', forgetPress, true);
		window.addEventListener('blur', clear);
		document.addEventListener('visibilitychange', hidden);
		return () => {
			window.removeEventListener('pointerup', up, true);
			window.removeEventListener('pointercancel', forgetPress, true);
			window.removeEventListener('blur', clear);
			document.removeEventListener('visibilitychange', hidden);
			presses.clear();
		};
	});
	function ignoreArrivingPress(event: MouseEvent) {
		// detail is 0 for a click from the keyboard (Enter, Space): never ignored.
		if (event.detail === 0) return;
		const button = rowButtonAt(event.target);
		const kind = rowButtonKind(button);
		if (!kind) return;
		const clickAt = eventTime(event);
		const pointerId = 'pointerId' in event && typeof event.pointerId === 'number' ? event.pointerId : undefined;
		const press = presses.take(pointerId, clickAt, button);
		// A press that began on another button (Stop, before Talk took its
		// place) is never a press on this one. Without a press of its own
		// (assistive technology, a script) the click's time stands in. Every
		// guard in the row judges this one time: the arrival guard, and Stop
		// under a double tap on Send (isStrayStopPress).
		const began = press ? (press.target === button ? press.at : null) : clickAt;
		if (began !== null && !arrivals.ignores(kind, began, event.detail)
			&& !(kind === 'stop' && isStrayStopPress(began))) return;
		// The seat remembers it: a double tap's second press must not reach a
		// button that has the seat by then (Stop back at a queue handoff).
		arrivals.noteIgnored(kind, press?.at ?? clickAt);
		event.preventDefault();
		event.stopPropagation();
	}

	let sendClusterRef = $state<HTMLDivElement | null>(null);

	// ===== The phone's movement (phone/card-motion.ts) =====
	const SEAT_BUTTON: Record<RowButton, string> = { mic: '.voice-btn', talk: '.call-circle', send: '.send-btn', busy: '.send-btn', stop: '.stop-btn' };
	const seatButton = (kind: RowButton) => sendClusterRef?.querySelector<HTMLElement>(SEAT_BUTTON[kind]) ?? null;
	let rowBefore: { chat: string | null; row: RowButton[]; sign: SVGElement | null } | null = null;
	$effect.pre(() => {
		void actionRow;
		untrack(() => {
			const circle = rowBefore?.row.at(-1);
			if (rowBefore && circle) rowBefore.sign = (seatButton(circle)?.querySelector('svg')?.cloneNode(true) as SVGElement | undefined) ?? null;
		});
	});
	$effect(() => {
		const row = actionRow;
		const chat = $activeSession.sessionId;
		const was = rowBefore;
		rowBefore = { chat, row, sign: null };
		// Another chat's row is a new row, and the desktop's keeps its own ways.
		if (!phone || !was || (was.chat !== chat && was.chat !== null)) return;
		if (was.row.at(-1) !== row.at(-1)) turnSign(seatButton(row.at(-1)!), was.sign);
		// Stop makes room for Send by stepping over to the mic's other side.
		if (row[0] === 'stop' && was.row[0] !== 'stop') {
			play(seatButton('stop'), [{ transform: 'scale(0.6)', opacity: 0 }, { transform: 'none', opacity: 1 }], { spring: springs.quick });
		}
	});

	/** The phone composer: the phone app, or a web window at phone width. */
	const phone = $derived(phoneLayout.active);
	/** The phone composer is still hearing or writing down words. */
	const dictating = $derived(phone && (isRecording || isTranscribing));
	/** A new chat on the phone: the text is written on the page, not in the card. */
	const newPage = $derived(phone && newSession);
	let surfaceRef = $state<HTMLDivElement | null>(null);
	let newChatStartRef = $state<NewChatStart | null>(null);
	const editorDom = () => (editorRef?.getEditor()?.view.dom as HTMLElement | undefined) ?? null;
	$effect(() => {
		const island = islandRef;
		const surface = surfaceRef;
		if (!island || !surface) return;
		return followCard({
			island,
			surface,
			text: () => (newPage ? null : editorDom()?.closest<HTMLElement>('.editor-shell') ?? null),
			line: () => island.querySelector<HTMLElement>('.composer-line'),
			onPage: () => newPage
		});
	});

	/**
	 * What the editor shows. A restored draft is a document in `inputValue`, so
	 * the editor is asked. Chips are drawn wider than their text, and a new line
	 * needs its own room: neither is plain.
	 */
	let written = $state({ text: '', plain: true });
	$effect(() => {
		void inputValue;
		const text = editorRef?.getText() ?? '';
		const message = editorRef?.getMessage() ?? '';
		written = { text, plain: uploadedFiles.length === 0 && !/[\r\n]/.test(text) && message.trim() === text.trim() };
	});
	/** The words and the buttons share one line while the words fit between them (phoneTextBeside). */
	let textBeside = $state(true);
	/** The chat whose words that is about: another chat's draft takes the place it fits. */
	let placedChat: string | null | undefined;
	let areaRef = $state<HTMLDivElement | null>(null);
	let fitRef = $state<HTMLSpanElement | null>(null);
	const oneLine = $derived(phone && !newPage && textBeside);
	const shownChat = $derived($activeSession.sessionId);
	$effect(() => {
		const chat = shownChat;
		const { text, plain } = written;
		const area = areaRef;
		const words = fitRef;
		const cluster = sendClusterRef;
		if (!phone || !area || !words || !cluster || typeof ResizeObserver === 'undefined') return;
		// Reports once at the start too, so also when the words changed and no width did.
		const observer = new ResizeObserver(() => {
			textBeside = phoneTextBeside({
				area: area.clientWidth, buttons: cluster.offsetWidth, words: words.offsetWidth, plain,
				beside: textBeside || placedChat !== chat, draft: !!text || !plain
			});
			placedChat = chat;
		});
		for (const part of [area, words, cluster]) observer.observe(part);
		return () => observer.disconnect();
	});

	/** A new chat's words are large until they are a message to read back. */
	let large = $state(true);
	$effect(() => {
		const length = written.text.length;
		untrack(() => {
			const next = writtenLarge(length, large) && length < fitsUpTo - 8;
			if (next) fitsUpTo = Infinity;
			if (next === large) return void tick().then(fitWords);
			large = next;
			if (!newPage) return;
			const from = next ? 0.7 : 1.35;
			void tick().then(() => play(editorDom(), [{ transform: `scale(${from})`, opacity: 0.4, transformOrigin: '0 100%' }, { transform: 'none', opacity: 1, transformOrigin: '0 100%' }], { spring: springs.quick }));
		});
	});
	/** The branch list under a new chat's line is open. */
	let branchListOpen = $state(false);
	/**
	 * The words stand on their line and grow up from it, so only the keyboard,
	 * the branch list, the panel or a turned phone moves the line. The layout is
	 * final at once; the group is drawn moving there.
	 */
	$effect(() => {
		const area = areaRef;
		if (!newPage || !area || typeof ResizeObserver === 'undefined') return;
		let at: number | null = null;
		const observer = new ResizeObserver(() => {
			const line = area.querySelector<HTMLElement>('.new-chat-start');
			if (!line?.offsetParent) return;
			const words = editorDom()?.closest<HTMLElement>('.textarea-wrapper');
			const now = line.offsetTop;
			// The line and its branch, on however many rows large text needs, stay clear of the panel.
			const where = line.querySelector('.where, .fork-line:only-of-type');
			if (where) area.style.setProperty('--branch-height', `${where.getBoundingClientRect().bottom - line.getBoundingClientRect().top + 14}px`);
			const from = at === null ? 0 : at - now;
			at = now;
			if (Math.abs(from) > 2) for (const part of [words, line]) play(part, [{ transform: `translateY(${from}px)` }, { transform: 'none' }], { spring: springs.move });
			fitWords();
		});
		observer.observe(area);
		for (const part of area.children) observer.observe(part);
		return () => observer.disconnect();
	});
	// The panel and the list need the room the keyboard takes.
	$effect(() => {
		if (newPage && (toolsOpen || branchListOpen)) untrack(() => editorRef?.blur());
	});
	/** Words that no longer fit above their line in the large size take the small one; then they scroll, with the end in view. */
	let fitsUpTo = Infinity;
	function fitWords() {
		const shell = editorDom()?.closest<HTMLElement>('.tiptap-editor');
		if (!newPage || !shell) return;
		const length = untrack(() => written.text.length);
		if (large && shell.scrollHeight > shell.clientHeight + 4) {
			fitsUpTo = length;
			large = false;
		}
		shell.toggleAttribute('data-more', shell.scrollHeight > shell.clientHeight + 4);
		const caret = editorRef?.getEditor()?.state.selection;
		if (!large && (!caret || caret.to >= editorRef!.getEditor()!.state.doc.content.size - 1)) void tick().then(() => { shell.scrollTop = shell.scrollHeight; });
	}

	/** A sideways swipe anywhere on the page changes its project. */
	let swipeFrom: { x: number; y: number } | null = null;
	function swipeStart(event: TouchEvent) {
		const target = event.target as Element | null;
		const selecting = !(window.getSelection()?.isCollapsed ?? true);
		swipeFrom = !newPage || event.touches.length !== 1 || selecting || target?.closest('.composer-panel, .send-cluster, .autocomplete-panel')
			? null : { x: event.touches[0].clientX, y: event.touches[0].clientY };
	}
	function swipeEnd(event: TouchEvent) {
		const from = swipeFrom;
		swipeFrom = null;
		if (!from || !(window.getSelection()?.isCollapsed ?? true)) return;
		const { clientX, clientY } = event.changedTouches[0];
		const step = projectSwipe(clientX - from.x, clientY - from.y);
		if (!step) return;
		// Not also a tap on what the finger left.
		if (event.cancelable) event.preventDefault();
		if (stepProject(step)) newChatStartRef?.ripple(clientX, 1.4);
		else play(areaRef, [{ transform: 'none' }, { transform: `translateX(${step * -14}px)`, offset: 0.3 }, { transform: 'none' }], { spring: springs.quick });
	}

	/** Each key sends a ripple along the line from under the caret. */
	function rippleFromCaret() {
		const view = editorRef?.getEditor()?.view;
		if (!newPage || !view?.hasFocus()) return;
		newChatStartRef?.ripple(view.coordsAtPos(view.state.selection.head).left);
	}
	/** The first message is on its way from the page to its bubble. */
	let flying = $state(false);
	function flyFromPage() {
		const editor = editorDom();
		// Attachments are drawn as chips there and as cards here: they just arrive.
		if (!newPage || !editor || uploadedFiles.length > 0) return;
		flying = true;
		void flyFirstMessage(editor, newChatStartRef?.lineElement() ?? null, () => islandRef?.querySelector<HTMLElement>('[data-context-track]') ?? null).finally(() => { flying = false; });
	}

	// Voice recording state (bindable from VoiceRecorder) is declared with
	// isUploading above, since the send button's state reads all three.

	// Error display — shared between file upload errors and voice recording errors
	let errorMessage = $state('');
	// This composer's dictation error (VoiceRecorder): shown with the notices
	// above the box, never in the action row (#1631).
	let dictationError = $state<string | null>(null);

	// Autocomplete state
	let showCommandAutocomplete = $state(false);
	let showFileAutocomplete = $state(false);
	$effect(() => {
		if (phone && areaRef && (showCommandAutocomplete || showFileAutocomplete)) return followMenuRoom(areaRef, newPage);
	});
	let composerFocused = $state(false);
	let mobileControlsOpen = $state(false);
	/** The sheet that is open on the phone, for its openers' expanded state. */
	let mobileLineSheet = $state<ComposerSheetKind | null>(null);
	/** The phone's tasks and watches: Tasks is among its tools from it. */
	let mobileTasks = $state<ComposerTasksState | null>(null);
	/** What runs this chat and how full its context is, for the phone's status line and tools. */
	let mobileSetup = $state<ComposerSetupState | null>(null);
	let mobileUsage = $state<ComposerUsageState | null>(null);
	let toolsOpen = $state(false);
	let composerPanelRef = $state<ComposerPanel | null>(null);
	let controlsDockRef = $state<ControlsDock | null>(null);
	const composerUid = $props.id();
	const controlsPanelId = `${composerUid}-chat-controls`;
	const toolPanelId = `${composerUid}-tools`;
	const openMobileSheet = (kind: ComposerSheetKind) => controlsDockRef?.setMobileSheet(kind);
	let commandJustSelected = false;
	let commandAutocompleteRef = $state<CommandAutocomplete | null>(null);
	let fileAutocompleteRef = $state<FileAutocomplete | null>(null);

	// Island ref
	let islandRef = $state<HTMLDivElement | null>(null);

	// A narrow column (a side panel open beside the chat on a desktop window)
	// gives the controls row a second line: see `.composer-narrow` here, in
	// ControlsDock and in ContextPillBar. The window can be wide while the
	// column is not, so this reads the column's own width. It never reads the
	// contents, so chips and labels arriving after the first paint cannot flip
	// it and move the composer.
	const NARROW_COMPOSER_PX = 520;
	let columnRef = $state<HTMLDivElement | null>(null);
	let composerNarrow = $state(false);
	$effect(() => {
		const column = columnRef;
		if (!column || phone) {
			composerNarrow = false;
			return;
		}
		const read = () => {
			const width = column.clientWidth;
			composerNarrow = width > 0 && width < NARROW_COMPOSER_PX;
		};
		read();
		if (typeof ResizeObserver === 'undefined') return;
		const observer = new ResizeObserver(read);
		observer.observe(column);
		return () => observer.disconnect();
	});
	let mobileComposerExpanded = $state(false);
	// Mobile buttons can lose focus when disabled (voice preparation), and touch
	// browsers need not focus them at all. Retain interaction ownership until the
	// user explicitly moves outside the composer, rather than relying on focus.
	let composerInteractionOwned = false;
	/** The mobile composer shell is a platform decision, not a window width. */
	function isMobileComposerViewport(): boolean {
		return platform.isMobile;
	}
	// `compact` means "not the empty-hero layout" and is true on desktop as soon
	// as a session has messages. Collapse / toolbar-inert is mobile-shell only.
	const mobileViewport = $derived(platform.isMobile);
	// A draft in a non-git folder runs Local. The desktop row's mode bar enforces
	// this while mounted; the phone's sits in the sheet, unmounted until opened.
	$effect(() => {
		if (phone && newSession && ($activeSession.project || $activeSession.projectV2Id) && !draftIsGitRepo($git, $activeSession) && $activeSession.worktreeIntent !== 'local') {
			activeSession.setWorktreeIntent('local', { persist: false });
		}
	});
	const mobileCollapsed = $derived(
		composerShell().shouldCollapse({
			compact,
			mobileViewport,
			hasDraft: inputValue.trim().length > 0,
			expanded: mobileComposerExpanded,
			composerFocused,
			controlsOpen: mobileControlsOpen,
			commandAutocompleteOpen: showCommandAutocomplete,
			fileAutocompleteOpen: showFileAutocomplete
		})
	);
	let expandPointerActive = $state(false);
	const toolbarPointerBlocked = $derived(
		composerShell().shouldBlockToolbarPointer({
			collapsed: mobileCollapsed,
			expandPointerActive,
			mobileViewport
		})
	);

	let mobileReconcileRaf: number | null = null;
	let mobileComposerDestroyed = false;
	let expandPointerCleanup: (() => void) | null = null;
	let expandPointerTimeout: ReturnType<typeof setTimeout> | null = null;

	function isComposerOwnedNode(target: EventTarget | Node | null): boolean {
		if (!(target instanceof Node)) return false;
		if (islandRef?.contains(target)) return true;
		return target instanceof Element && !!target.closest('[data-composer-owned-overlay="true"]');
	}

	function reconcileMobileComposer() {
		if (!isMobileComposerViewport()) return;
		mobileComposerExpanded = composerShell().reconcileExpanded(
			mobileComposerExpanded,
			{
				compact,
				hasDraft: inputValue.trim().length > 0,
				composerFocused,
				controlsOpen: mobileControlsOpen,
				commandAutocompleteOpen: showCommandAutocomplete,
				fileAutocompleteOpen: showFileAutocomplete,
				activeElementOwned: isComposerOwnedNode(document.activeElement),
				interactionOwned: composerInteractionOwned
			}
		);
	}

	function scheduleMobileComposerReconciliation() {
		if (!compact || !isMobileComposerViewport()) return;
		if (mobileReconcileRaf !== null) cancelAnimationFrame(mobileReconcileRaf);
		// Focusout, pointerdown, and a portaled sheet's focus restoration settle in
		// separate microtasks. Reconcile on the next frame against final ownership.
		tick().then(() => {
			if (mobileComposerDestroyed) return;
			mobileReconcileRaf = requestAnimationFrame(() => {
				mobileReconcileRaf = null;
				if (!mobileComposerDestroyed) reconcileMobileComposer();
			});
		});
	}

	function clearExpandPointerGuard() {
		expandPointerCleanup?.();
		expandPointerCleanup = null;
		if (expandPointerTimeout !== null) {
			clearTimeout(expandPointerTimeout);
			expandPointerTimeout = null;
		}
		expandPointerActive = false;
	}

	function armExpandPointerGuard() {
		if (!mobileCollapsed || expandPointerActive) return;
		expandPointerActive = true;
		const onFinish = () => {
			expandPointerCleanup = null;
			window.removeEventListener('pointerup', onFinish, true);
			window.removeEventListener('pointercancel', onFinish, true);
			// pointerup is followed by click in the same turn; release after it.
			expandPointerTimeout = setTimeout(() => {
				expandPointerTimeout = null;
				expandPointerActive = false;
			}, 0);
		};
		window.addEventListener('pointerup', onFinish, true);
		window.addEventListener('pointercancel', onFinish, true);
		expandPointerCleanup = () => {
			window.removeEventListener('pointerup', onFinish, true);
			window.removeEventListener('pointercancel', onFinish, true);
		};
	}

	function keepMobileComposerExpanded() {
		if (isMobileComposerViewport()) mobileComposerExpanded = true;
	}

	function isComposerActionNode(target: EventTarget | null): boolean {
		return target instanceof Element && !!target.closest('.controls-dock, [data-composer-owned-overlay="true"]');
	}

	function handleComposerPointerDown(event: PointerEvent) {
		if (!isMobileComposerViewport()) return;
		armExpandPointerGuard();
		composerInteractionOwned = isComposerActionNode(event.target);
		mobileComposerExpanded = true;
	}

	function handleDocumentFocusIn(event: FocusEvent) {
		if (!isMobileComposerViewport()) return;
		// Body focus is a side effect of disabled controls/native pickers, not a
		// deliberate keyboard move to another control.
		if (event.target === document.body || event.target === document.documentElement) return;
		composerInteractionOwned = isComposerActionNode(event.target);
		scheduleMobileComposerReconciliation();
	}

	function handleDocumentPointerDown(event: PointerEvent) {
		if (!compact || !isMobileComposerViewport()) return;
		// A surface that acts beside the composer: tapping it neither closes the
		// keyboard nor opens or collapses the composer under the finger.
		if (event.target instanceof Element && event.target.closest('[data-keeps-composer]')) return;
		if (isComposerOwnedNode(event.target)) {
			armExpandPointerGuard();
			composerInteractionOwned = isComposerActionNode(event.target);
			mobileComposerExpanded = true;
			return;
		}
		// A transcript/background tap is an explicit request to leave the empty
		// composer. Blurring first makes the deferred ownership check deterministic
		// even when the tapped element itself cannot receive focus.
		composerInteractionOwned = false;
		if (isComposerOwnedNode(document.activeElement) && document.activeElement instanceof HTMLElement) {
			document.activeElement.blur();
		}
		editorRef?.blur();
		scheduleMobileComposerReconciliation();
	}

	onDestroy(() => {
		mobileComposerDestroyed = true;
		if (mobileReconcileRaf !== null) cancelAnimationFrame(mobileReconcileRaf);
		clearExpandPointerGuard();
	});

	onMount(() => {
		document.addEventListener('pointerdown', handleDocumentPointerDown);
		document.addEventListener('focusin', handleDocumentFocusIn);
		return () => {
			document.removeEventListener('pointerdown', handleDocumentPointerDown);
			document.removeEventListener('focusin', handleDocumentFocusIn);
		};
	});

	/** A keystroke took attachments out of the draft; they stay one tap away (#1263). */
	function offerChipUndo(filenames: string[], undo: () => void): () => void {
		const what = filenames.length === 1 ? filenames[0] : `${filenames.length} attachments`;
		const id = notify.banner(`Removed ${what}.`, {
			severity: 'info', persist: false, duration_ms: 8000, action: { label: 'Undo', onClick: undo }
		});
		return () => notify.dismissLive(id);
	}

	// Click-to-focus: the input area is taller than one text line, and clicks
	// landing on its padding (or the textarea wrapper) used to be dead. Any
	// click not already consumed by a real control focuses the editor, so the
	// whole upper half of an empty composer behaves like the text field.
	// Autocomplete panels render upward OUTSIDE .input-area, so their rows never
	// pass through here; selection inside them keeps working untouched.
	function handleEditorAreaClick(event: MouseEvent) {
		if (event.defaultPrevented) return;
		if (!(event.target instanceof Element)) return;
		// Buttons/inputs handle themselves (e.g. the inline file-chip remove).
		// Nor is the phone's status line, its panel, or a new chat's line and branch.
		if (event.target.closest('button, a, input, select, textarea, .composer-line, .composer-panel, .fork-line, .where, .list')) return;
		// A chip's own click positions the caret — only bare padding forwards.
		if (event.target.closest('[data-file-chip], .file-chip')) return;
		event.preventDefault();
		editorRef?.focus();
	}

	// Handle input changes for autocomplete
	function handleInputChange() {
		// Slash command autocomplete
		if (commandJustSelected) {
			commandJustSelected = false;
		} else if (inputValue.startsWith('/')) {
			const slashContent = inputValue.slice(1);
			const spaceIndex = slashContent.indexOf(' ');
			// Dismiss once user types text after a space (they've moved past command selection)
			// e.g., "/compact " still shows (trailing space only), but "/compact arg" dismisses.
			// A new line (Shift+Enter) also moves past the command.
			showCommandAutocomplete = !/[\r\n]/.test(slashContent) &&
				(spaceIndex === -1 || slashContent.slice(spaceIndex + 1).trim().length === 0);
		} else {
			showCommandAutocomplete = false;
		}

		mentionAwaitingProject = !mentionsAvailable && hasAtMention(plainTextValue) ? $activeSession.sessionId : null;
		updateFileAutocomplete();
	}

	// A chat's project can arrive just after an @ was typed (reload metadata):
	// open the menu then. Only for that keystroke, never for a restored draft.
	$effect(() => {
		if (!mentionsAvailable) return;
		untrack(() => {
			const typedInThisChat = mentionAwaitingProject !== null && mentionAwaitingProject === $activeSession.sessionId;
			mentionAwaitingProject = null;
			if (typedInThisChat) updateFileAutocomplete();
		});
	});

	// File autocomplete (@mentions)
	// Use plain text for detection to avoid false positives from chip @paths
	function updateFileAutocomplete() {
		if (mentionsAvailable && hasAtMention(plainTextValue)) {
			const atInfo = extractAtMentionQuery(plainTextValue);
			if (atInfo) {
				const query = atInfo.query;
				if ((query.length > 0 && /^\s/.test(query)) || /[\r\n]/.test(query)) {
					// @ followed immediately by whitespace → not a mention; a new line
					// (Shift+Enter) ends the mention too
					showFileAutocomplete = false;
				} else if (!query.includes('/') && query.includes(' ')) {
					// Root level query contains a space → only keep open if user is typing
					// a known virtual folder name (e.g., "Chat History")
					const knownFolders = ['Chat History', 'Notes', 'Subagents'];
					showFileAutocomplete = knownFolders.some(
						folder => folder.toLowerCase().startsWith(query.toLowerCase())
					);
				} else {
					showFileAutocomplete = true;
				}
			} else {
				showFileAutocomplete = false;
			}
		} else {
			showFileAutocomplete = false;
		}
	}

	/**
	 * Say why a send did not go out, at once and where the user is looking: a
	 * live banner. A plain notification only adds to the bell's count (in the
	 * closed drawer on a phone), so the refused tap read as a dead button.
	 */
	function refuseSend(message: string, severity: NotificationSeverity) {
		notify.banner(message, { severity, persist: false, duration_ms: 6000 });
	}

	// One send per user action (#858). Every send path (Send, Enter, a
	// submitted slash command, Send anyway, Compact first) comes through here,
	// and the checks below await before the composer is cleared; a second
	// click or tap in that window would read the same text and send it again.
	// Once the composer is cleared it holds a new message: that send waits for
	// this one's cold-cache check, so two sends keep their order, then goes
	// (#1344). Held until the check has answered.
	let pendingSubmit: { cleared: boolean; done: Promise<void> } | null = null;
	// A submission outlives an unmounted composer and still sends in its place
	// in line (#1444). Refused then, its words go into its chat's draft
	// (keepRefusedSend), and the composer showing that chat shows it again.
	let composerGone = false;
	const stopShowingDraft = onDraftChanged((chat) => {
		const state = get(activeSession);
		if (ownsComposer() && chat === prevSessionId && state.sessionId === chat) addToComposerDraft(state.draft);
	});
	onDestroy(() => {
		composerGone = true;
		stopShowingDraft();
	});
	// Where a send is waiting behind an earlier check. It still shows its words
	// in the composer, so another activation there is the same message again
	// and is dropped. A waiter left behind by a chat switch gives up when it
	// wakes; it does not stand in the way of a send from the new place.
	let waitingSend: SendDestination | null = null;

	// Send clears the composer at the click, and an empty composer offers Talk
	// in Send's place. The Send circle keeps the slot through a double click's
	// window, and until the send has passed its checks, so the second click of
	// a double click on Send cannot start a call.
	const DOUBLE_ACTIVATION_MS = 500;
	// With no seat held, Stop appears in a chat in the place Send just left
	// (the circles sit at the row's end). Until this time, Stop ignores pointer
	// presses: the second press of a double tap on Send. Armed only when a
	// press on the Send circle sends in a chat while Stop is not shown (on the
	// start screen the composer moves away as the chat opens), and ended by
	// the next submit, and it holds only for the chat the send went to (a chat
	// switch inside the window shows another chat's Stop); Stop's keyboard
	// activation and its confirmation are never ignored. A Stop press is judged
	// by when it began (ignoreArrivingPress, the row's one press time), so a
	// stall right after the send cannot use up the window and a touch held
	// past it still counts as made inside it.
	let strayStop: { until: number; destination: SendDestination } | null = null;
	const isStrayStopPress = (pressedAt: number) => !!strayStop && pressedAt < strayStop.until
		&& stillAtDestination(strayStop.destination, composerPlace());
	function holdSendCircle(): () => void {
		sendCircleHolds += 1;
		let windowOver = false;
		let sendSettled = false;
		let held = true;
		const end = () => {
			if (!held || !windowOver || !sendSettled) return;
			held = false;
			sendCircleHolds -= 1;
		};
		setTimeout(() => { windowOver = true; end(); }, DOUBLE_ACTIVATION_MS);
		return () => { sendSettled = true; end(); };
	}

	/** `sendPressAt`: when the Send circle was pressed in a chat with no Stop beside it. */
	async function handleSubmit(compactBeforeSend = false, sendPressAt: number | null = null) {
		// Before anything waits or starts (a project's setup): a send held here
		// would go out by itself once the dictation ends.
		if (dictating) {
			if ((editorRef?.getMessage() ?? '').trim() || uploadedFiles.length > 0) refuseSend(DICTATING_NOTICE.message, DICTATING_NOTICE.tone);
			return;
		}
		strayStop = null;
		if (pendingSubmit) {
			if (!pendingSubmit.cleared) return;
			// Nothing typed since the clear (a second Enter): the same action
			// again, not a message. Waiting would send what is typed later.
			if (!(editorRef?.getMessage() ?? '').trim() && uploadedFiles.length === 0) return;
			if (waitingSend && stillAtDestination(waitingSend, composerPlace(), { adoptedOwnChat: true })) return;
		}
		// The submission is accepted: its place among this chat's sends is
		// taken now, before any wait below, so a send made elsewhere meanwhile
		// (the Browser panel) goes after it (#1444). Every path that sends
		// nothing gives it up.
		const turn = activeSession.reserveSend();
		try {
			await submitInTurn(compactBeforeSend, turn, sendPressAt);
		} finally {
			turn.cancel();
		}
	}

	async function submitInTurn(compactBeforeSend: boolean, turn: SendReservation, sendPressAt: number | null) {
		if (pendingSubmit) {
			// New chat or a switch during the wait: the words stay as the draft
			// of the chat they were typed in (session-change effect).
			const clickedIn = captureDestination(composerPlace());
			waitingSend = clickedIn;
			try {
				while (pendingSubmit) await pendingSubmit.done;
			} finally {
				if (waitingSend === clickedIn) waitingSend = null;
			}
			if (!stillAtDestination(clickedIn, composerPlace(), { adoptedOwnChat: true })) return;
		}
		let settle!: () => void;
		const submit = { cleared: false, done: new Promise<void>((resolve) => { settle = resolve; }) };
		pendingSubmit = submit;
		const releaseSendCircle = holdSendCircle();
		const release = () => {
			if (pendingSubmit === submit) pendingSubmit = null;
			settle();
			releaseSendCircle();
		};
		try {
			await submitComposer(compactBeforeSend, release, turn, sendPressAt);
		} finally {
			release();
		}
	}

	async function submitComposer(compactBeforeSend: boolean, composerCleared: () => void, turn: SendReservation, sendPressAt: number | null) {
		if (!ownsComposer() || heldForCatalog || heldForSetup || (compacting && !compactBeforeSend)) return;
		// The chat this message was typed in. The checks below and the store's
		// restore wait can await; a New chat or chat switch in that window must
		// not carry the message into the view the user moved to (#1077).
		const destination = captureDestination(composerPlace());
		if (projectLane !== 'chat' && !catalogHoldWaived && activeSession.composerAwaitingProjectCatalog) {
			if (!(await holdForProjectCatalog())) return;
		}
		// Set the project up on the picked worker first ("Set up & send"). Only
		// with something to send: an empty composer is refused below as usual.
		const need = setupNeed;
		if (need && projectLane !== 'chat' && ((editorRef?.getMessage() ?? '').trim() || uploadedFiles.length > 0)) {
			if (!(await holdForProjectSetup(need))) return;
		}
		// Get serialized message from editor (includes inline @path references).
		// A note chip goes as this worker's path only to a chat this worker runs,
		// else as `@Notes/<id>`. A new chat follows its "Runs on" pick and a
		// message held for a move goes as references. For an open chat the store
		// asks the server after its last wait, right before the frame is written:
		// any earlier answer can be stale by then after a hand-off (#1364).
		const pathPrompt = editorRef?.getMessage() ?? '';
		const referencePrompt = editorRef?.getMessage({ notesAsReferences: true }) ?? '';
		let finalPrompt = pathPrompt;
		let notesRunHere: (() => Promise<boolean>) | undefined;
		if (referencePrompt !== pathPrompt) {
			// The chat the message is for, as captured at Send: during a reload's
			// restore the store has no id yet but the editor already holds the
			// chat, and that is still an open chat, not a new one.
			const openChat = destination.chat;
			if (openChat && !moveWait) {
				finalPrompt = referencePrompt;
				// Read when asked: a move queued meanwhile holds the message too.
				notesRunHere = async () => !(await notesGoAsReferences({ sessionId: openChat, deviceIntent: null }, !!moveWait));
			} else if (notesGoAsReferences({ sessionId: openChat, deviceIntent: $activeSession.deviceIntent }, !!moveWait) === true) {
				finalPrompt = referencePrompt;
			}
		}

		// Surface WHY a send is blocked instead of silently swallowing the click,
		// which read as a dead app. The guards keep the message in the composer and
		// (except for an empty composer) name the missing piece with a toast.
		const block = evaluateSubmitGuards({
			hasPrompt: !!finalPrompt.trim() || uploadedFiles.length > 0,
			isUploading,
			isDictating: dictating,
			isCreatingWorktree: $activeSession.isCreatingWorktree,
			// An opened chat whose agent is still loading sends without one; the
			// backend keeps the chat's own agent (#418).
			hasProfile: !!$activeSession.profile || (!!$activeSession.sessionId && !!$activeSession.bindingUnhydrated?.profile),
			hasAnyProfile: $profiles.length > 0,
			hasProject: !!$activeSession.project || !!$activeSession.projectV2Id,
			// The project guard is a code-lane requirement; the projectless lanes
			// would otherwise refuse every send.
			mode: projectLane,
			isBoundSession: !!$activeSession.sessionId
		});
		if (block) {
			if (block.notice) refuseSend(block.notice.message, block.notice.tone);
			return;
		}

		// A large chat with a cold provider cache: ask first (#1831). The check
		// runs after Send has cleared the composer, so the composer collapses at
		// the click rather than when the answer lands, which shifted the
		// transcript on a slow send (#933). A held send puts the text back.
		const sendingTo = $activeSession.sessionId;
		const coldCheck = !compactBeforeSend && sendingTo && !$activeSession.isStreaming
			? async () => {
				const blocked = await coldSendBlocks(sendingTo);
				// The view moved during the check: the text stays with its chat.
				return !blocked && ownsComposer() && stillAtDestination(destination, composerPlace());
			}
			: undefined;

		// Append any legacy uploaded files (from file upload button) to the end
		// Note: Files added via @ autocomplete are now inline chips, not in uploadedFiles
		const withUploads = (text: string) => uploadedFiles.length > 0
			? [text.trim(), uploadedFiles.map(f => `@${f.path}`).join(' ')].filter(Boolean).join('\n\n')
			: text;
		const messageToSend = withUploads(finalPrompt);
		const notesForm = notesRunHere ? { pathPrompt: withUploads(pathPrompt), runsHere: notesRunHere } : undefined;

		// Send the message, optionally queued behind a server-owned compaction.
		// sendMessage clears the composer before its first await, and holds the
		// next send until the cold check has answered so two sends keep order.
		// It sends in the place taken at the click (handleSubmit).
		if (sendPressAt !== null) strayStop = { until: sendPressAt + DOUBLE_ACTIVATION_MS, destination };
		await sendMessage(messageToSend, destination, compactBeforeSend, coldCheck, composerCleared, notesForm, turn);
	}

	/**
	 * Hold a send until the project catalog answers, so a new chat's
	 * remembered project and branch are in place first (#1636). The text stays
	 * in the composer throughout. True when the send may go on.
	 */
	async function holdForProjectCatalog(): Promise<boolean> {
		const navigation = getInitGeneration();
		heldForCatalog = true;
		let timer: ReturnType<typeof setTimeout> | undefined;
		const loaded = await Promise.race([
			appData.whenProjectCatalogLoaded().then(() => true),
			new Promise<boolean>(resolve => { timer = setTimeout(() => resolve(false), CATALOG_HOLD_MS); }),
		]);
		clearTimeout(timer);
		heldForCatalog = false;
		// The view moved on: the text stays with the view it was typed in.
		if (!ownsComposer() || getInitGeneration() !== navigation || get(activeSession).sessionId) return false;
		if (loaded) activeSession.resolveComposerDefaultsAfterCatalog();
		if (!loaded || appData.projectCatalogFailed) {
			catalogHoldWaived = true;
			refuseSend("Projects didn't load, so your usual project and branch may not be set. Check them, then send again.", 'warning');
			return false;
		}
		return true;
	}

	/**
	 * Hold a new chat's send while its project is set up on the picked worker.
	 * The text stays in the composer throughout; true when the send may go on
	 * (the view is still this new chat and the worker now has the project).
	 */
	async function holdForProjectSetup(need: NewChatSetupNeed): Promise<boolean> {
		const navigation = getInitGeneration();
		const ready = await newChatSetup.run(need);
		if (!ownsComposer() || getInitGeneration() !== navigation || get(activeSession).sessionId) return false;
		return ready;
	}

	// Actually send the message. There is no send-later fork: a send during a live
	// turn still goes out, and the backend decides when the model sees it (mid-turn
	// steer, or the start of the next turn). Until then it renders as a pending
	// bubble at the tail of the transcript.
	/** Where this composer is now, for the send-destination checks. */
	function composerPlace() {
		return { sessionId: get(activeSession).sessionId, editorOwner: prevSessionId };
	}

	async function sendMessage(
		finalPrompt: string,
		destination: SendDestination,
		compactBeforeSend = false,
		mayGo?: () => Promise<boolean>,
		released?: () => void,
		notesForm?: { pathPrompt: string; runsHere: () => Promise<boolean> },
		turn?: SendReservation
	) {
		if (!ownsComposer()) return;
		// Enforce the same capability as the hidden worktree checkbox, even if
		// remembered intent changes before the context bar's effect has flushed.
		const repository = git.current;
		if (!$activeSession.sessionId && repository.hydrated
			&& (repository.projectId === $activeSession.projectV2Id || repository.projectId === $activeSession.project)
			&& repository.sessionId === null && repository.worktreeId === $activeSession.worktreeId
			&& (repository.status?.is_git_repo === false || !!repository.status?.enclosing_repository_root)) {
			activeSession.setWorktreeIntent('local', { persist: false });
		}
		composerSuggestion.invalidate();
		// Mark that we're sending - prevents onDestroy from overwriting the cleared draft
		// This is critical for the first message when the component gets destroyed/recreated
		messageSent = true;
		newChatSendNavigation = destination.chat === null ? destination.navigation : null;

		// Collect the staged upload paths this message references, BEFORE the
		// composer state is cleared below. Two consumers, both server-side:
		// auto-worktree migrates them into the new worktree directory, and a turn
		// placed on another device lifts them into durable upload blobs. Neither
		// applies to a plain local turn — the backend simply ignores the list
		// then — so they are always collected and the decision is made there.
		// Extract from both uploadedFiles (legacy) and inline file chips in the editor.
		let pendingPaths: string[] | undefined;
        let pendingReferences: import('$lib/api/rewind').UploadReference[] = [];
		{
            const chips = editorRef?.getEditor() ? extractFileChips(editorRef.getEditor()!) : [];
            // Identity is carried by restored chips. A new chip at the same path
            // is still a fresh upload and must lift its own bytes.
            pendingReferences = chips.flatMap(c => c.uploadReference ? [c.uploadReference] : []);
            // An @ mention is text for the agent, never an upload: the server refuses it here.
            const chipPaths = chips.filter(c => !c.uploadReference && isUploadChip(c)).map(c => c.fullPath);
			const legacyPaths = uploadedFiles.map(f => f.full_path);
			const allPaths = [...new Set([...chipPaths, ...legacyPaths])];
			pendingPaths = allPaths.length ? allPaths : undefined;
		}

		// Snapshot state needed to restore the input on failure. Capturing BEFORE
		// clearing means a failed interrupt / dropped WS doesn't lose the user's
		// typed prompt or uploaded attachments — we repopulate the editor.
		const sendingNavigation = getInitGeneration();
		// A refusal names its reason by setting the error or worktree banner. One
		// already showing from an earlier attempt is not that reason, so watch
		// for either to be set during this send.
		const reasonAtSend = { error: $activeSession.error, worktreeError: $activeSession.worktreeError };
		const reasonSet = { error: false, worktreeError: false };
		// The chat a New chat send made: New chat taking a session with no
		// navigation since. Its words belong there if refused (#1444).
		let madeChat: string | null = null;
		let away = false;
		const stopWatchingReason = activeSession.subscribe(s => {
			if (s.error !== reasonAtSend.error) reasonSet.error = true;
			if (s.worktreeError !== reasonAtSend.worktreeError) reasonSet.worktreeError = true;
			if (destination.chat === null && !madeChat && s.sessionId && getInitGeneration() === destination.navigation) madeChat = s.sessionId;
		});
		const priorDraftJSON = getDraftJSON();
		const priorInputValue = inputValue;
		const priorUploadedFiles = uploadedFiles;
		// The draft is cleared below, before the cold-cache check lets the
		// message go: a reload in that wait finds the words here (S3).
		const pendingNote = mayGo || notesForm
			? notePendingSend(destination.chat, priorDraftJSON, priorUploadedFiles.map((f) => f.full_path).filter(Boolean))
			: null;

		flyFromPage();
		inputValue = '';
		uploadedFiles = [];
		recall.reset();

		if (!phone) noteSend(editorRef?.getEditor()?.view.dom, finalPrompt);
		// Clear editor content. Words an earlier refused send put back go out
		// with this one.
		editorRef?.clear();
		if (pendingSubmit) pendingSubmit.cleared = true;
		retirePutBack(destination.chat);

		// Clear draft immediately (not debounced) - important because
		// the component may be destroyed/recreated when isEmptyState changes
		saveDraftImmediately('');

		// Every refusal names its reason in the session's error or worktree
		// banner; this covers one that does not, including one that left an
		// earlier attempt's banner standing.
		const nameRefusal = (held: boolean) => {
			const now = get(activeSession);
			if ((now.error && reasonSet.error) || (now.worktreeError && reasonSet.worktreeError)) return;
			// Left and reopened this chat while the send waited: it was called off.
			// A send held by the cold-cache check is otherwise named by its notice.
			const calledOff = !stillAtDestination(destination, composerPlace(), { adoptedOwnChat: true });
			if (calledOff) refuseSend(SEND_MOVED_MESSAGE, 'warning');
			// A held send's notice was in the composer that has gone.
			else if (!held || composerGone) refuseSend('Message not sent. Try again.', 'warning');
		};

		// `held`: the send was held back before it went out (the cold-cache
		// notice says why), so the text comes back without a refusal toast.
		const restoreOnFailure = (held = false) => {
			// An account change or log-out retired this composer and cleared
			// every draft; nothing of the old account's words comes back, held
			// or not (PR #1212 review S1).
			if (!ownsComposer()) return;
			// The user has moved on, or this composer has gone: no snapshot of it
			// decides anything. The words, upload chips included, go in front of the
			// draft their chat has now, the chat being the one sent to or the one
			// this send made (#1636). A New chat page that was left: kept for New chat.
			const moved = movedAwayFrom(destination, composerPlace());
			if (composerGone || moved) {
				const paths = priorUploadedFiles.map((f) => f.full_path).filter(Boolean);
				const files = JSON.stringify(restoreMessageDocument('', paths));
				const words = !paths.length ? priorDraftJSON : hasComposerDraft(priorDraftJSON) ? joinDrafts(priorDraftJSON, files) : files;
				const chat = destination.chat ?? madeChat;
				if (moved) refuseSend(chat ? SEND_MOVED_MESSAGE : KEPT_UNSENT_MESSAGE, 'warning');
				else nameRefusal(held);
				if (held) messageSent = false;
				if (moved && !chat) pendingQueue.keepWords({ doc: words, at: destination.order, away });
				else keepRefusedSend(destination, chat, words);
				return;
			}
			nameRefusal(held);
			// A slow create can fail after the user started a new message: put
			// the refused one back in front of it instead of replacing it.
			// Several refused sends come back in the order they were sent.
			const restored = putBackUnsent(destination, priorDraftJSON, getDraftJSON());
			uploadedFiles = [...priorUploadedFiles, ...uploadedFiles];
			editorRef?.addToContent(restored);
			inputValue = editorRef?.getMessage() ?? priorInputValue;
			saveDraftImmediately(restored);
			messageSent = false;
		};

		const collapseMobileComposer = () => {
			if (!isMobileComposerViewport()) return;
			// The dock owns the drawer state; resetting the expansion latch alone
			// leaves the drawer open and prevents the composer from collapsing.
			controlsDockRef?.setMobileSheet(null);
			// Closing the drawer restores focus to its toolbar trigger. Release
			// that focus too, or deferred reconciliation reopens the empty composer.
			if (isComposerOwnedNode(document.activeElement) && document.activeElement instanceof HTMLElement) {
				document.activeElement.blur();
			}
			composerInteractionOwned = false;
			mobileComposerExpanded = composerShell().reconcileExpanded(
				mobileComposerExpanded,
				{
					compact,
					hasDraft: false,
					composerFocused: false,
					controlsOpen: false,
					commandAutocompleteOpen: false,
					fileAutocompleteOpen: false,
					activeElementOwned: false
				},
				'successful-send'
			);
			editorRef?.blur();
		};

		// A note send holds the next send until its frame is written (the
		// store's onDispatched) or the send ended without one (finally below).
		// Not at the note answer, which lands before the frame, and not when the
		// store send returns: a voice call's send returns only once its
		// acknowledgement arrives or times out, and a draft put back then would
		// go out again with the next send. Other sends let the next one go once
		// the cold-cache check has answered.
		const holdUntilDispatched = !!notesForm;

		// Once, when the store has the note form's answer or the send ended
		// without asking (refused, held, thrown).
		let notesFormSettled = !notesForm;
		const settleNotesForm = () => {
			if (notesFormSettled) return;
			notesFormSettled = true;
			dropPendingSend(pendingNote);
		};

		try {
			let mayGoNow = true;
			try {
				// The draft is already cleared, so the check counts as part of the
				// send: an update reload waits for it as it waits for the request.
				mayGoNow = mayGo ? await trackSend(mayGo) : true;
			} finally {
				if (!holdUntilDispatched) released?.();
				// A note's form is asked inside the store send: the pending note
				// waits for that answer.
				if (!notesForm) {
					// Handed over or about to be put back: either way the note is done,
					// so a reload never brings back words the server already has.
					dropPendingSend(pendingNote);
				}
			}
			if (!mayGoNow) {
				restoreOnFailure(true);
				return;
			}
			const late = notesForm
				? { notesForm: { pathPrompt: notesForm.pathPrompt, runsHere: () => trackSend(notesForm.runsHere).finally(settleNotesForm) } }
				: {};
			const sent = await activeSession.sendMessage(finalPrompt, {
				...late,
				...(holdUntilDispatched && released ? { onDispatched: released } : {}),
				...(pendingPaths?.length ? { pendingUploadPaths: pendingPaths } : {}),
                ...(pendingReferences.length ? { pendingUploadReferences: pendingReferences } : {}),
				...(compactBeforeSend ? { compactFirst: true } : {}),
				...(turn ? { turn } : {}),
				...(destination.chat ? {} : { onAwayRefused: () => { away = true; } }),
				// Re-checked once the store knows its target (after a reload's
				// restore wait); false sends nothing and lands in restoreOnFailure.
				// A New chat counts as the chat an earlier send of it created: the
				// store sends there only for that chat (#1444).
				stillAtDestination: () => stillAtDestination(destination, composerPlace(), { adoptedOwnChat: true }),
			});
			if (sent === false) restoreOnFailure();
			else if (ownsComposer() && !mobileComposerDestroyed && getInitGeneration() === sendingNavigation) {
				if (compactBeforeSend) coldNotice = null;
				// A first send can adopt a new session id before it resolves (notably
				// worktree creation). Only actual navigation retires its drawer close.
				collapseMobileComposer();
			}
		} catch (err) {
			console.error('[ChatInput] sendMessage threw', err);
			restoreOnFailure();
		} finally {
			settleNotesForm();
			// Ended, with or without a frame: the next send may go. Released
			// already at dispatch; the release is bound to this send, so a
			// second call is a no-op and never frees a later send.
			released?.();
			stopWatchingReason();
		}
	}

	// Handle keydown for textarea
	function handleKeyDown(e: KeyboardEvent) {
		if (e.key !== 'ArrowUp') recall.stopWaiting();
		// Ctrl/Cmd+S stashes the draft. Only while the composer has focus: the
		// browser's own Save keeps working everywhere else.
		if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 's' && !e.isComposing) {
			e.preventDefault();
			if (!e.repeat) stashDraft();
			return true;
		}
		// Never turn an IME confirmation, held key, or modifier shortcut into Send.
		if (e.isComposing || e.keyCode === 229 || e.repeat || e.ctrlKey || e.altKey || e.metaKey) return;
		if (ghostReply) {
			const action = suggestionKey(e);
			if (action) {
				e.preventDefault();
				e.stopImmediatePropagation();
				if (action === 'accept') acceptSuggestion();
				else composerSuggestion.invalidate();
				return true;
			}
		}
		// Let command autocomplete handle the event first
		if (commandAutocompleteRef && showCommandAutocomplete) {
			const handled = commandAutocompleteRef.handleKeyDown(e);
			if (handled) return;
		}

		// Let file autocomplete handle the event
		if (fileAutocompleteRef && showFileAutocomplete) {
			const handled = fileAutocompleteRef.handleKeyDown(e, editorRef?.getText() ?? plainTextValue);
			if (handled) return;
		}

		// ArrowUp in an empty composer recalls earlier prompts; ArrowDown steps
		// back toward the empty composer. Editing a recalled prompt ends recall.
		if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && !e.shiftKey && (recall.active || e.key === 'ArrowUp')) {
			if (recallPrompt(e.key === 'ArrowUp' ? 'up' : 'down')) {
				e.preventDefault();
				return true;
			}
		}

		// Check for mobile device
		const isTouchDevice = window.matchMedia('(pointer: coarse)').matches;
		const hasNoFinePointer = !window.matchMedia('(any-pointer: fine)').matches;
		const isMobile = isTouchDevice || (hasNoFinePointer && ('ontouchstart' in window));

		// On desktop, Enter sends; on mobile, let Enter create newlines
		if (e.key === 'Enter' && !e.shiftKey && !isMobile) {
			e.preventDefault();
			handleSubmit();
		}
	}

	// Handle command selection
	async function handleCommandSelect(command: Command, andSubmit?: boolean) {
		showCommandAutocomplete = false;
		commandJustSelected = true;

		// Insert the command into the input
		inputValue = `/${command.name} `;
		editorRef?.setContent(`/${command.name} `);
		await tick();

		if (andSubmit) {
			handleSubmit();
		} else {
			editorRef?.focus();
		}
	}

	// Handle file selection (including chat history and note items)
	function handleFileSelect(file: FileItem) {
		// For directories, replace @ mention with path (with trailing /) and keep autocomplete open
		if (file.type === 'directory') {
			// Handle empty path (going back to root) - just show @
			const newPath = file.path ? (file.path.endsWith('/') ? file.path : file.path + '/') : '';
			editorRef?.replaceAtMention(newPath);
			// Update inputValue to keep autocomplete state in sync
			const atStartIndex = findLastAtMentionIndex(inputValue);
			if (atStartIndex !== -1) {
				inputValue = inputValue.substring(0, atStartIndex) + '@' + newPath;
			}
			tick().then(() => editorRef?.focus());
			return;
		}

		// For files, chat history, notes, and subagents, insert as inline chip
		const chipType = file.type === 'chat_history' ? 'chat_history' :
						 file.type === 'note' ? 'note' :
						 file.type === 'subagent' ? 'subagent' : 'file';

		editorRef?.insertFileChipReplacingMention({
			path: file.path,
			filename: file.name,
			fullPath: file.path,
			size: file.size || 0,
			type: chipType,
			mention: true,
			// Sent as `@Notes/<id>` if the chat runs elsewhere at send time (#1364).
			noteId: chipType === 'note' ? file.note_id ?? null : null
		});

		// Update inputValue to reflect text after chip insertion (for autocomplete state)
		inputValue = editorRef?.getMessage() ?? '';
		showFileAutocomplete = false;

		tick().then(() => editorRef?.focus());
	}

	// File upload
	//
	// The chat lane is projectless, so its files cannot go to the project
	// endpoint. They go to one shared directory under the workspace root — not
	// one per session, because a brand-new chat has no session id at the moment
	// the user picks a file. `CHAT_MODE_TOOL_SURFACE` grants that lane a `Read`
	// pinned to this directory, which is what makes the resulting @ref openable.
	// Mirrors `CHAT_UPLOADS_DIRNAME` in app/core/session_modes.py.
	const CHAT_UPLOADS_DIRNAME = 'chat-uploads';
	/** How long an upload waits for the open chat's owner before refusing. */
	const OWNER_WAIT_MS = 5000;

	/**
	 * Upload one composer attachment to whichever endpoint this lane owns.
	 * Both call sites (the picker and the drop handler) go through here so the
	 * two can never drift onto different targets.
	 */
	/**
	 * Which compose a result belongs to (#1659): the chat it started in, or a New
	 * chat together with the chat its own send turns it into. Taking the created
	 * id is not a navigation (it keeps the init generation); opening another chat
	 * or a fresh New chat is.
	 */
	type ComposeOrigin = { sessionId: string | null; navigation: number; at: number };
	/** The chat each New-chat compose (by its navigation) took as its id. */
	const composeAdoptions = new Map<number, string>();
	function captureOrigin(): ComposeOrigin {
		return { sessionId: $activeSession.sessionId, navigation: getInitGeneration(), at: Date.now() };
	}
	/**
	 * Whether the composer still shows the compose the result started in. Once
	 * it names a chat (from the start, or the New chat took its created id),
	 * that chat open is that compose open, however it was reached: opened again
	 * from the list, or left and come back to (both move the navigation count).
	 * A New chat that has not taken an id is one slot: any New chat open is it,
	 * as before #1659 (the count also moves on first landing and on pressing New
	 * chat again, without the user leaving).
	 */
	function originIsOpen(origin: ComposeOrigin): boolean {
		const chat = originChat(origin);
		return chat !== null
			? $activeSession.sessionId === chat
			: $activeSession.sessionId === null;
	}
	/** The chat the origin names now: a New chat's created id once it took one. */
	function originChat(origin: ComposeOrigin): string | null {
		return origin.sessionId ?? composeAdoptions.get(origin.navigation) ?? null;
	}

	async function uploadComposerFile(file: File, origin: ComposeOrigin): Promise<FileUploadResponse> {
		// The upload belongs to the chat it started in: never send it to the
		// target of a chat opened meanwhile.
		if (!originIsOpen(origin)) throw { detail: UPLOAD_CHAT_CHANGED };
		// Where it goes follows who runs the chat (#1659): composerUploadTarget
		// is the one decision. Owner not known yet: wait for the row or /live.
		let target = composerUploadTarget($activeSession, projectLane);
		const waitFor = originChat(origin);
		if (target.kind === 'wait' && waitFor) {
			const owner = await activeSession.waitForOwner(waitFor, OWNER_WAIT_MS);
			if (owner === 'left') throw { detail: UPLOAD_CHAT_CHANGED };
			if (owner !== 'known') throw { detail: UPLOAD_OWNER_UNKNOWN };
			target = composerUploadTarget($activeSession, projectLane);
		}
		switch (target.kind) {
			case 'chat':
				return api.uploadFile('/workspace/upload', file, undefined, undefined, CHAT_UPLOADS_DIRNAME);
			case 'session':
				return api.uploadFile(`/sessions/${encodeURIComponent(target.sessionId)}/upload`, file);
			case 'project':
				return api.uploadFile(
					`/projects/${target.project}/upload`,
					file,
					$activeSession.sessionId ?? undefined,
					$activeSession.worktreeIntent === 'worktree' ? $activeSession.worktreeId ?? undefined : undefined
				);
			case 'blocked':
				throw { detail: target.reason };
			default:
				throw { detail: UPLOAD_OWNER_UNKNOWN };
		}
	}

	/**
	 * Put what a composer action produced into the chat it started in: the open
	 * editor while that chat is still open, otherwise that chat's stored draft,
	 * never the editor of a chat opened meanwhile (#1659). After a sign-out or
	 * account change it is dropped with the old account's composer.
	 */
	function placeInChat(origin: ComposeOrigin, intoEditor: () => void, doc: JSONContent) {
		if (!ownsComposer()) return;
		if (originChat(origin) === null && (composerGone || getInitGeneration() !== origin.navigation)) {
			pendingQueue.keepWords({ doc: JSON.stringify(doc), at: origin.at });
		} else if (originIsOpen(origin)) {
			intoEditor();
			inputValue = editorRef?.getMessage() ?? '';
		} else {
			appendToChatDraft(originChat(origin), doc);
		}
	}

	/** Place one uploaded file as a chip in the chat it was attached in. */
	function placeUploadedChip(origin: ComposeOrigin, result: FileUploadResponse) {
		const chip = { path: result.path, filename: result.filename, fullPath: result.full_path, size: result.size, type: 'file' as const };
		placeInChat(origin, () => editorRef?.insertFileChip(chip), {
			type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'fileChip', attrs: chip }] }]
		});
	}

	function triggerFileUpload() {
		const block = attachBlockNow();
		if (block) {
			errorMessage = block;
			return;
		}
		fileInputRef?.click();
	}

	async function handleFileUpload(event: Event) {
		const input = event.target as HTMLInputElement;
		const files = input.files;
		if (!files || files.length === 0) return;
		// A code-lane upload needs the project in the URL; a chat-lane one has no
		// project by construction and must not be turned away for missing it.
		if (attachBlockNow()) return;

		const origin = captureOrigin();
		uploadsPending += 1;
		errorMessage = '';
		try {
			for (const file of Array.from(files)) {
				const result = await uploadComposerFile(file, origin);
				if (result.filename !== file.name && !result.filename.startsWith(file.name.replace(/\.[^.]+$/, ''))) {
					console.warn(`[Upload] Filename mismatch! Uploaded "${file.name}" but server returned "${result.filename}"`);
				}
				// An inline chip at the cursor, in the chat it was attached in.
				placeUploadedChip(origin, result);
			}
		} catch (error: unknown) {
			console.error('Upload failed:', error);
			const err = error as { detail?: string };
			errorMessage = `Upload failed: ${err.detail || 'Unknown error'}`;
		} finally {
			uploadsPending -= 1;
			input.value = '';
		}
	}

	// Handle transcription result from VoiceRecorder
	async function handleTranscription(text: string) {
		if (!ownsComposer()) return;
		editorRef?.appendText(text);
		inputValue = editorRef?.getMessage() ?? '';
		await tick();
		editorRef?.focus();
	}

	// Live dictation writes straight into the editor as it is spoken. The editor
	// owns a span for it and replaces that span on every update, so a transcript
	// that revises a word mid-sentence corrects in place instead of stuttering.
	function handleLiveText(text: string) {
		if (!ownsComposer()) return;
		editorRef?.streamText(text);
		inputValue = editorRef?.getMessage() ?? '';
	}

	function handleLiveCommit() {
		if (!ownsComposer()) return;
		editorRef?.commitDictation();
		inputValue = editorRef?.getMessage() ?? '';
	}

	function handleLiveDiscard() {
		editorRef?.discardDictation();
		inputValue = editorRef?.getMessage() ?? '';
	}

	// Drag and drop file upload with errors shown by the composer.
	let isDragging = $state(false);

	function handleDragEnter(e: DragEvent) {
		e.preventDefault();
		e.stopPropagation();
		// Voice has no upload target at all (and no attach button in the dock), so
		// its drop zone never invites a drop it would only have to refuse.
		if (!attachSupported) return;
		isDragging = true;
	}

	function handleDragLeave(e: DragEvent) {
		e.preventDefault();
		e.stopPropagation();
		const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
		if (
			e.clientX < rect.left ||
			e.clientX > rect.right ||
			e.clientY < rect.top ||
			e.clientY > rect.bottom
		) {
			isDragging = false;
		}
	}

	function handleDragOver(e: DragEvent) {
		e.preventDefault();
		e.stopPropagation();
	}

	async function handleDrop(e: DragEvent) {
		e.preventDefault();
		e.stopPropagation();
		isDragging = false;

		if (!e.dataTransfer?.files?.length) return;
		// Voice has nowhere to put a dropped file; ignore it rather than banner an
		// error the user cannot act on.
		if (!attachSupported) return;

		const dropBlock = attachBlockNow();
		if (dropBlock) {
			errorMessage = dropBlock;
			return;
		}

		const origin = captureOrigin();
		uploadsPending += 1;
		errorMessage = '';
		try {
			for (const file of Array.from(e.dataTransfer.files)) {
				const result = await uploadComposerFile(file, origin);
				placeUploadedChip(origin, result);
			}
		} catch (error: unknown) {
			console.error('Upload failed:', error);
			const err = error as { detail?: string };
			errorMessage = `Upload failed: ${err.detail || 'Unknown error'}`;
		} finally {
			uploadsPending -= 1;
		}
	}
</script>

<div
	class="chat-input-wrapper"
	data-ui-mount={UI_MOUNT.chatInput}
	class:phone-composer={phone}
	class:desktop-composer={!phone}
	class:new-page={newPage}
	class:written-small={newPage && !large}
	class:one-line={oneLine}
	class:flying
	class:tools-open={toolsOpen}
	class:list-open={branchListOpen}
	class:has-draft={hasMessageContent}
	class:dictating={isRecording || isTranscribing}
	class:mobile-collapsed={mobileCollapsed}
	class:mobile-toolbar-blocked={toolbarPointerBlocked}
	class:mobile-controls-open={mobileControlsOpen}
	onfocusout={scheduleMobileComposerReconciliation}
	data-no-drawer-swipe={newPage ? '' : undefined}
	ontouchstart={newPage ? swipeStart : undefined}
	ontouchend={newPage ? swipeEnd : undefined}
	role="region"
	aria-label="Chat input with file drop"
>
	<div
		class="chat-input-container"
		class:composer-narrow={composerNarrow}
		bind:this={columnRef}
		role="region"
		aria-label="File drop zone"
		ondragenter={handleDragEnter}
		ondragleave={handleDragLeave}
		ondragover={handleDragOver}
		ondrop={handleDrop}
	>
		{#if isDragging}
			<div class="drag-overlay">
				<div class="drag-overlay-content">
					<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
					<span>Drop files to attach</span>
				</div>
			</div>
		{/if}
		<!-- Hidden file input -->
		<input
			type="file"
			bind:this={fileInputRef}
			onchange={handleFileUpload}
			class="hidden"
			multiple
			accept="*/*"
		/>

		<!-- Error Message (upload errors, voice recording errors) -->
		{#if errorMessage}
			<Banner severity="error" message={errorMessage} dismissible onDismiss={() => (errorMessage = '')} />
		{/if}
		{#if dictationError}
			<Banner severity="error" message={dictationError} dismissible onDismiss={clearSttError} />
		{/if}

		<!-- Agents cannot start here yet (no license, or no provider ready):
		     say what is missing instead of failing later. -->
		{#if gateBlocksComposer($agentGate, $anyCredential)}
			<Banner severity="warning" message={$agentGate?.reason ?? ''} />
		{/if}

		<!-- Worktree Error Message -->
		{#if $activeSession.worktreeError}
			<Banner severity="warning" message={$activeSession.worktreeError} dismissible onDismiss={() => activeSession.clearWorktreeError()} />
		{/if}

		<!-- Usage limit: when it resets, "Resume at reset" once, and Cancel once armed (#1831). -->
		<LimitResumeBanner
			sessionId={$activeSession.sessionId}
			messages={$activeSession.messages}
			streaming={$activeSession.isStreaming}
			canAct={$isAdmin}
		/>

		{#if coldNotice && coldNotice.sessionId === $activeSession.sessionId}
			<Banner
				severity="warning"
				message={compacting ? 'Starting compaction. Queuing your message to send next…' : coldNotice.text}
				action={compacting ? undefined : { label: 'Compact first', onClick: compactFirst }}
				secondaryAction={compacting ? undefined : { label: 'Send anyway', onClick: sendAnyway }}
				dismissible={!compacting}
				onDismiss={() => (coldNotice = null)}
			/>
		{/if}

		<form
			onsubmit={(e) => {
				e.preventDefault();
				const sendCircle = compact && !!(e.submitter as HTMLElement | null)?.classList.contains('send-btn') && !circles.includes('stop');
				handleSubmit(false, sendCircle ? performance.now() : null);
			}}
			onpointerdown={handleComposerPointerDown}
		>
			<!-- The box: the text across the top, and under it attach, the controls
			     row and the circles. The text never changes the layout around
			     it. The phone draws the box as a layer of its own, so its edge
			     can move without moving anything else (card-motion.ts). -->
			<div class="chat-island" class:voice-live={auraMode !== 'off'} bind:this={islandRef}>
				{#if newPage && !platform.isMobile}<div class="page-projects"><ProjectNames /></div>{/if}
				{#if phone}<div class="composer-surface" bind:this={surfaceRef} aria-hidden="true"></div>{/if}
				<VoiceAura mode={newPage ? 'off' : auraMode} level={() => levelFromBands(get(globalSttAudio).bands)}
					origin={() => sendClusterRef?.querySelector('.voice-btn')} />
				<!-- The editor. The whole area forwards pointer events to the Tiptap
				     editor so the padding around the text line is clickable too — an
				     empty composer reads as one target. The autocomplete panels
				     (positioned upward OUTSIDE this element) are unaffected: they are
				     never inside this element's event path. -->
				<!-- svelte-ignore a11y_click_events_have_key_events -->
				<!-- svelte-ignore a11y_no_static_element_interactions -->
				<div class="input-area" onclick={handleEditorAreaClick} bind:this={areaRef}>
					{#if phone}
						<!-- Before the text in the page, as they are on the screen. -->
						{#if !newPage}
							<ComposerLine
								sheetOpen={mobileControlsOpen}
								openSheet={mobileLineSheet}
								panelId={controlsPanelId}
								setup={mobileSetup}
								usage={mobileUsage}
								onEffort={(value) => { void controlsDockRef?.setEffort(value); }}
								onToggleFast={() => controlsDockRef?.toggleFast()}
								onSelectSpeed={(speed) => controlsDockRef?.setSpeed(speed)}
								onNoEffort={() => composerPanelRef?.toggle()}
								onOpenSheet={openMobileSheet}
							/>
						{/if}
						<ComposerPanel
							bind:this={composerPanelRef}
							bind:open={toolsOpen}
							id={toolPanelId}
							newChat={newSession}
							toolButton={() => areaRef?.querySelector<HTMLElement>('[data-tools-toggle]') ?? null}
							sheetOpen={mobileControlsOpen}
							openSheet={mobileLineSheet}
							sheetId={controlsPanelId}
							{agentNeeded}
							setup={mobileSetup}
							usage={mobileUsage}
							onEffort={(value) => { void controlsDockRef?.setEffort(value); }}
							onToggleFast={() => controlsDockRef?.toggleFast()}
							onSelectSpeed={(speed) => controlsDockRef?.setSpeed(speed)}
							onToggleAway={() => { void controlsDockRef?.toggleAway(); }}
							tasks={mobileTasks}
							{browserOpen}
							{onBrowserToggle}
							{onBrowserPreload}
							{terminal}
							onOpenSheet={openMobileSheet}
						/>
						<span class="words-fit" aria-hidden="true"><span bind:this={fitRef}>{(written.text || ghostReply || composerPlaceholder).slice(0, 120)}</span></span>
					{/if}
					<!-- Attach: a circle left of the text (bottom-left once it wraps).
					     A code-lane upload lands in the project's or worktree's
					     uploads dir; a chat-lane one in the workspace's shared
					     chat-uploads dir. -->
					<button type="button" class="composer-attach" onclick={triggerFileUpload} disabled={attachDisabled}
						aria-label={isUploading ? 'Uploading' : 'Attach files'} title={attachTitle}>
						{#if isUploading}
							<svg class="composer-attach-spin" width="18" height="18" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9" stroke-width="2" stroke-dasharray="40" stroke-dashoffset="12" /></svg>
						{:else if phone}
							<Paperclip size={20} strokeWidth={1.75} aria-hidden="true" />
						{:else}
							<Plus size={18} strokeWidth={2} aria-hidden="true" />
						{/if}
					</button>
					{#if phone}
						<ComposerToolButton open={toolsOpen} newChat={newSession} setup={mobileSetup} panelId={toolPanelId} onToggle={(byKeys) => composerPanelRef?.toggle(byKeys)} />
					{/if}
					<!-- Textarea with autocomplete -->
					<div class="textarea-wrapper">
						<CommandAutocomplete
							bind:this={commandAutocompleteRef}
							inputValue={inputValue}
							projectId={$activeSession.project}
							worktreeId={$activeSession.worktreeIntent === 'worktree' ? $activeSession.worktreeId ?? undefined : undefined}
							sessionId={$activeSession.sessionId ?? undefined}
							model={$activeSession.modelOverride ?? undefined}
							profileId={$activeSession.profile || undefined}
							settingsKey={commandSettingsKey}
							mode={$activeSession.mode}
							visible={showCommandAutocomplete}
							onSelect={handleCommandSelect}
							onClose={() => showCommandAutocomplete = false}
						/>

						<FileAutocomplete
							bind:this={fileAutocompleteRef}
							inputValue={plainTextValue}
							projectId={mentionProjectId}
							subagentProjectId={subagentProjectId}
							profileId={$activeSession.profile}
							worktreeId={mentionWorktreeId}
							sessionId={$activeSession.sessionId ?? undefined}
							visible={showFileAutocomplete}
							onSelect={handleFileSelect}
							onClose={() => showFileAutocomplete = false}
						/>

						<TiptapEditor
							bind:this={editorRef}
							onBeforeDestroy={beforeEditorDestroy}
							placeholder={composerPlaceholder}
							suggestion={ghostReply}
							onAcceptSuggestion={acceptSuggestion}
							initialContent={initialComposerDraft}
							disabled={!$anyCredential}
							onTextChange={(text) => {
								inputValue = text;
								// Also update plain text for autocomplete (without chip @path serialization)
								plainTextValue = editorRef?.getText() ?? '';
								handleInputChange();
								rippleFromCaret();
							}}
							onUserInput={() => { if (!isUploading) typedAt = performance.now(); composerSuggestion.invalidate(); recall.reset(); }}
							onKeyDown={handleKeyDown}
							onLargePaste={handleLargePaste}
							onChipsRemoved={offerChipUndo}
							onFocusChange={(focused) => {
								composerFocused = focused;
								if (focused) keepMobileComposerExpanded();
								else scheduleMobileComposerReconciliation();
							}}
						/>
					</div>
					{#if newPage}
						<NewChatStart
							bind:this={newChatStartRef}
							bind:listOpen={branchListOpen}
							sheetOpen={mobileControlsOpen}
							{agentNeeded}
							usage={mobileUsage}
							sheetId={controlsPanelId}
							listening={isRecording}
							level={() => levelFromBands(get(globalSttAudio).bands)}
							onOpenSheet={openMobileSheet}
							onOpenSetting={(setting) => { void composerPanelRef?.openSetting(setting); }}
						/>
					{/if}

					<!-- The circles: dictate, then Talk, Send or the spinner, then Stop.
					     Talk shows while there is nothing to send; Send once there is.
					     Stop must remain reachable whenever session work is live,
					     including with a draft; Send can queue that draft
					     independently. StopButton confirms first when background
					     agents are live. A circle that is not shown takes no room:
					     the others move over (owner decision, 2026-11-14). -->
					<div class="send-cluster" data-thumb-bar={newPage ? 'new-chat' : undefined} class:stop-leads={circles.includes('stop') && !circles.includes('send')} bind:this={sendClusterRef} onpointerdowncapture={notePress} onclickcapture={ignoreArrivingPress}>
						{@render recorder()}
						<PromptStashMenu
							entries={$promptStash}
							open={stashOpen}
							onOpenChange={(open) => { stashOpen = open; }}
							onRestore={restoreStashed}
							onDelete={deleteStashed}
						/>
						<!-- Keep a starting call mounted when Talk trades places with Send. -->
						{@render talk()}
						{#if circles.includes('busy')}
							<!-- Creating worktree, or a send held for the project catalog or a project setup - show spinner -->
							{#if heldForCatalog}<span class="sr-only" role="status">Loading projects…</span>{/if}
							{@const busyLabel = heldForSetup ? `Setting up on ${$newChatSetup.workerName}…` : heldForCatalog ? 'Loading projects…' : 'Creating worktree'}
							<button type="button" class="send-btn creating-worktree" disabled title={busyLabel} aria-label={busyLabel}>
								<svg class="w-3.5 h-3.5 animate-spin" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
									<circle cx="12" cy="12" r="10" stroke="currentColor" stroke-width="2" fill="none" stroke-dasharray="31.4" stroke-dashoffset="10" />
								</svg>
							</button>
						{:else if circles.includes('send')}
							<button
								type="submit"
								class="send-btn"
								class:send-btn--setup={!!setupNeed && !sendState.disabled}
								disabled={sendState.disabled}
								title={setupNeed && !sendState.disabled
									? `Set ${setupNeed.projectName} up on ${setupNeed.workerName}, then send — Enter`
									: stoppableWork && !sendState.disabled ? 'Send — Enter' : sendState.title}
								aria-label={setupNeed && !sendState.disabled ? 'Set up & send' : 'Send'}
							>
								{#if setupNeed && !sendState.disabled}<span class="send-btn-label">Set up &amp; send</span>{/if}
								<ArrowUp size={16} strokeWidth={2.4} aria-hidden="true" />
							</button>
						{/if}
						{#if circles.includes('stop')}
							<StopButton
								activeTasks={$activeSession.activeTasks}
								onStop={() => { composerSuggestion.invalidate(); activeSession.stopGeneration(); }}
							/>
						{/if}
					</div>
				</div>

				<!-- Controls row. ControlsDock owns access mode, the browser and
				     terminal toggles, model, effort and the context ring. -->
				<ControlsDock
					bind:this={controlsDockRef}
					newChat={newSession}
					{onBrowserToggle}
					{onBrowserPreload}
					{browserOpen}
					{terminal}
					panelId={controlsPanelId}
					inertToolbar={toolbarPointerBlocked}
					onTasksChange={(state) => { mobileTasks = state; }}
					onSetupChange={(state) => { mobileSetup = state; }}
					onUsageChange={(state) => { mobileUsage = state; }}
					onSheetOpenChange={(kind) => {
						mobileControlsOpen = !!kind;
						mobileLineSheet = kind;
						if (kind) keepMobileComposerExpanded();
						else scheduleMobileComposerReconciliation();
					}}
				/>
			</div>

			<!-- The context row under the box: a chat under way has its chips
			     (ContextPillBar decides which are selectors and which are read-only).
			     The phone composer has the selectors in its panel: a second,
			     hidden copy would share their dropdown state. -->
			{#if !phone && !newSession}
				<ContextPillBar />
			{/if}
		</form>

		{#if !phone && newSession}
			<!-- A new session's row: the `New session` region. Outside the form, since
			     its menus hold inputs and a modal of their own. -->
			<NewSessionSentence />
		{/if}
	</div>
</div>

<!-- The dictate mic and the Talk circle in the send slot. -->
{#snippet recorder()}
	<!-- Voice Input (delegated to VoiceRecorder component) -->
	<VoiceRecorder
		onTranscription={handleTranscription}
		onLiveText={handleLiveText}
		onLiveCommit={handleLiveCommit}
		onLiveDiscard={handleLiveDiscard}
		getOwner={() => get(activeSession).sessionId}
		sessionId={$activeSession.sessionId}
		onStart={() => {
			const editor = editorRef?.getEditor();
			if (editor) startComposerDictation(editor, get(activeSession).sessionId);
		}}
		disabled={!$anyCredential || (isUploading && !(phone && isRecording))}
		bind:isRecording
		bind:isTranscribing
		bind:error={dictationError}
	/>
{/snippet}

{#snippet talk()}
	<!-- Talk (VM19): starts a call on this conversation. On a fresh
	     composer it creates the conversation from the composer's picks
	     first (#1616) and reads "Talk to <agent>". It shows disabled with
	     the reason while it cannot start. -->
	<VoiceCallButton
		variant="circle"
		agentName={newSession ? agentName : null}
		bind:available={callAvailable}
		{showTalk}
		disabled={isUploading || isRecording || isTranscribing}
		disabledReason={isUploading ? 'Uploading files...' : isRecording ? 'Recording...' : isTranscribing ? 'Transcribing...' : null}
	/>
{/snippet}

<style>
	/* ===== DOCK =====
	   Mirrors the mockup's `.dock`: the composer floats over the transcript with
	   generous bottom padding and no surface of its own. */
	.chat-input-wrapper {
		padding: 0 0.75rem 0.75rem;
		flex-shrink: 0;
	}

	.chat-input-wrapper.desktop-composer {
		padding: 0 1.5rem 1.25rem;
	}

	/* The transcript's column. Also the positioning context for the drag overlay. */
	.chat-input-container {
		position: relative;
		max-width: var(--column-width);
		margin: 0 auto;
	}

	/* Drag overlay */
	.drag-overlay {
		position: absolute;
		inset: 0;
		z-index: 50;
		background: color-mix(in oklch, var(--popover) 95%, transparent);
		backdrop-filter: blur(8px);
		display: flex;
		align-items: center;
		justify-content: center;
		border-radius: calc(var(--radius, 10px) + 2px);
		animation: fadeIn 0.2s ease;
	}

	.drag-overlay-content {
		display: flex;
		align-items: center;
		gap: 0.5rem;
		padding: 1rem 1.5rem;
		border: 2px dashed var(--primary);
		border-radius: 0.75rem;
		background: color-mix(in oklch, var(--primary) 8%, transparent);
		color: var(--primary);
		font-weight: 500;
		font-size: 0.875rem;
	}

	.drag-overlay-content svg {
		width: 1.25rem;
		height: 1.25rem;
		flex-shrink: 0;
	}

	/* ===== THE BOX =====
	   A raised filled surface with a soft border. It deliberately establishes
	   NO stacking context (no backdrop-filter, no z-index) so the rows order
	   themselves: input area (z 20) < controls row (z 30, set in ControlsDock;
	   its popovers paint over the text) < the context row under the box (z 40,
	   set in ContextPillBar; its dropdowns open up over the box). `overflow`
	   stays VISIBLE: every popover in the composer opens out of these bounds. */
	.chat-island {
		/* The composer's round buttons follow the theme's corners, capped at
		   half the 32px button (a full circle). Themes write --radius in rem
		   for a 16px rem: the rule is twice that radius, so 0 is square,
		   0.25-0.375rem is a rounded square and 0.5rem and up is a circle.
		   This shell's root font is 14px (0.5rem = 7px), hence 16/7 rather
		   than 2: 0.5rem lands exactly on the 16px circle. Every button, focus
		   ring and recording glow in the composer reads this one value; the
		   phone shell (16px root, 40px buttons) sets its own. */
		--composer-btn-radius: min(calc(var(--radius, 10px) * 16 / 7), 16px);
		position: relative;
		display: flex;
		flex-direction: column;
		border-radius: var(--radius-composer);
		border: 1px solid var(--composer-border, var(--border));
		background: var(--composer-bg, var(--card));
		box-shadow: var(--composer-shadow, var(--shadow-s));
		transition: border-color 0.2s ease;
	}

	.chat-island:focus-within {
		border-color: var(--composer-border-focus, var(--border-strong));
	}

	/* ===== THE EDITOR ROW ===== */
	.input-area {
		position: relative;
		z-index: 20;
		display: flex;
		align-items: center;
		gap: 8px;
		padding: 12px 12px 4px 14px;
		min-height: 70px;
	}

	/* Dictating: the aura takes the bottom edge, so the controls over it step
	   back until they are reached for, and the hint comes into focus. */
	.chat-island > :global(.controls-dock),
	.chat-island :global(.composer-line) {
		transition: opacity 220ms ease;
	}
	.chat-island.voice-live > :global(.controls-dock:not(:hover):not(:focus-within)),
	.chat-island.voice-live :global(.composer-line:not(.out):not(:hover):not(:focus-within)) {
		opacity: 0.3;
	}
	.chat-island.voice-live :global(.ProseMirror p.is-editor-empty:first-child::before) {
		animation: voice-hint-in 260ms ease-out;
	}
	@keyframes voice-hint-in {
		from { opacity: 0; filter: blur(4px); }
	}

	/* An empty box still looks ready for a sentence or two. */
	.desktop-composer .textarea-wrapper :global(.tiptap-editor) {
		min-height: 2.6em;
	}

	/* Textarea wrapper — the autocomplete panels anchor to this. */
	.textarea-wrapper {
		flex: 1;
		min-width: 0;
		position: relative;
		background: transparent;
	}

	/* ===== THE LAYOUT =====
	   [ text ............................................................ ]
	   [+] [ access · browser · terminal      model · effort · ring ] [circles]
	   The editor row's box steps aside (display: contents) so attach, the
	   text and the circles are grid items of the box itself. */
	.desktop-composer .chat-island {
		display: grid;
		grid-template-columns: auto minmax(0, 1fr) auto;
		align-items: center;
	}
	.desktop-composer .input-area {
		display: contents;
	}
	.desktop-composer .textarea-wrapper {
		grid-row: 1;
		grid-column: 1 / -1;
		z-index: 20;
		padding: 14px 16px 2px;
	}
	.desktop-composer .composer-attach {
		position: relative;
		z-index: 20;
		grid-row: 2;
		grid-column: 1;
		margin: 0 0 8px 8px;
	}
	.desktop-composer .chat-island > :global(.controls-dock) {
		grid-row: 2;
		grid-column: 2;
		align-self: stretch;
		padding: 0 4px 8px;
	}
	.desktop-composer .send-cluster {
		grid-row: 2;
		grid-column: 3;
		position: relative;
		z-index: 20;
		margin: 0 8px 8px 0;
	}
	/* A narrow column: the controls get the box's full width on their own row
	   (wrapping in ControlsDock if they still need more), and attach and the
	   circles take the row under them, Send still in the bottom-right corner.
	   The circles (Stop and the stash included) never take width from the
	   controls this way.
	   [ text ...................................... ]
	   [ access · browser · terminal  model · effort ]
	   [+]                                 [circles] */
	.desktop-composer .composer-narrow .chat-island > :global(.controls-dock) {
		grid-row: 2;
		grid-column: 1 / -1;
		padding: 0 8px 0 9px;
	}
	.desktop-composer .composer-narrow .composer-attach,
	.desktop-composer .composer-narrow .send-cluster {
		grid-row: 3;
	}
	/* The circles now sit under the controls row (z 30), and the stash menu
	   opens upward over it: lift the circles above that row so the menu takes
	   its own clicks. The two rows' boxes never overlap, so this lifts only
	   what opens out of the circles. */
	.desktop-composer .composer-narrow .send-cluster {
		z-index: 31;
	}

	/* ===== THE CIRCLES =====
	   Attach and dictate are quiet icons, Talk or Send the one filled action at
	   the far right, cornered by --composer-btn-radius (a circle on most themes,
	   a square on sharp ones). Stop keeps its destructive tint. */
	.composer-attach {
		display: grid;
		place-items: center;
		flex: none;
		width: 32px;
		height: 32px;
		padding: 0;
		border: 0;
		border-radius: var(--composer-btn-radius);
		background: transparent;
		color: var(--muted-foreground);
		cursor: pointer;
		transition: background-color 0.15s ease, color 0.15s ease, transform 0.1s ease;
	}
	.composer-attach:hover:not(:disabled) {
		background: var(--hover-overlay);
		color: var(--foreground);
	}
	.composer-attach:active:not(:disabled) { transform: scale(0.94); }
	.composer-attach:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.composer-attach:disabled { opacity: 0.45; cursor: not-allowed; }
	.composer-attach-spin { animation: composer-attach-spin 0.9s linear infinite; }
	@keyframes composer-attach-spin { to { transform: rotate(360deg); } }

	/* ===== SEND CLUSTER ===== */
	.send-cluster {
		display: flex;
		align-items: center;
		align-self: center;
		gap: 6px;
		flex-shrink: 0;
	}

	/* Dictate: a quiet circle at rest, the same size in every state.
	   Listening and transcribing keep VoiceRecorder's own fills. */
	.input-area .send-cluster :global(.voice-btn) {
		width: 32px;
		height: 32px;
	}
	/* Every dictate state takes the composer corners: square on a square theme. */
	.chat-island .input-area .send-cluster :global(.voice-btn-wrapper),
	.chat-island .input-area .send-cluster :global(.voice-btn-wrapper .voice-btn) {
		border-radius: var(--composer-btn-radius);
	}
	.send-cluster :global(.voice-btn:not(.recording):not(.preparing):not(.transcribing)) {
		background: transparent;
		color: var(--muted-foreground);
	}
	.send-cluster :global(.voice-btn:not(.recording):not(.preparing):not(.transcribing):hover:not(:disabled)) {
		background: var(--hover-overlay);
		color: var(--foreground);
	}
	.send-cluster :global(.voice-btn:focus-visible) {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}

	.send-btn {
		display: grid;
		place-items: center;
		flex: none;
		width: 32px;
		height: 32px;
		padding: 0;
		background: var(--action);
		border: none;
		border-radius: var(--composer-btn-radius);
		color: var(--action-foreground);
		cursor: pointer;
		transition: background-color 0.15s ease, color 0.15s ease, transform 0.1s ease;
	}

	.send-btn:hover:not(:disabled) {
		background: var(--action-hover);
	}

	.send-btn:active:not(:disabled) {
		transform: scale(0.94);
	}

	.send-btn:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}

	/* "Set up & send": the circle grows into a labelled pill. */
	.send-btn.send-btn--setup {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		width: auto;
		padding: 0 10px 0 12px;
		border-radius: 999px;
		font-size: 0.78rem;
		font-weight: 600;
		white-space: nowrap;
	}
	/* Phones: the toolbar has no room for the label; the callout above the
	   composer says what Send will do (the button keeps its accessible name). */
	@media (max-width: 480px) {
		.send-btn.send-btn--setup {
			display: grid;
			width: 32px;
			padding: 0;
			border-radius: var(--composer-btn-radius);
		}
		.send-btn--setup .send-btn-label { display: none; }
	}

	/* Nothing to send yet: still the one landing point, held back. */
	.send-btn:disabled {
		opacity: 0.4;
		cursor: default;
	}

	/* Creating worktree: the full fill behind the spinner. */
	.send-btn.creating-worktree,
	.send-btn.creating-worktree:disabled {
		opacity: 1;
		cursor: wait;
	}

	/* Out-ranks StopButton's own corner rule. */
	.input-area .send-cluster :global(.stop-btn) {
		width: 32px;
		height: 32px;
		border-radius: var(--composer-btn-radius);
	}

	@keyframes fadeIn {
		from { opacity: 0; }
		to { opacity: 1; }
	}

	@media (prefers-reduced-motion: reduce) {
		.chat-island,
		.chat-island > :global(.controls-dock),
		.chat-island :global(.composer-line),
		.composer-attach,
		.send-btn {
			transition: none;
		}
		.chat-island.voice-live :global(.ProseMirror p.is-editor-empty:first-child::before) { animation: none; }
		.composer-attach-spin { animation: none; }
	}
</style>
