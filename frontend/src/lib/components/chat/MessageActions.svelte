<script lang="ts">
	import { copyText, COPY_ERROR_MESSAGE } from '$lib/utils/clipboard';
	/**
	 * MessageActions - Hover-only action buttons for chat messages
	 *
	 * Provides Copy and Read (for assistant messages), and Rewind (for user
	 * messages). In the Android app only, an assistant reply also gets a ⋯
	 * overflow menu holding "Report message" (Google Play generative-AI policy),
	 * which opens System > Help's report form as an AI content report with this
	 * message and its session filled in. Everywhere else there is no ⋯ and no
	 * report entry at all.
	 * The parent decides when the row is shown (hover/focus on desktop, always
	 * on mobile) and reserves its space so revealing it never reflows the chat.
	 */
	import { getContext, onDestroy, tick } from 'svelte';
	import { get, readable } from 'svelte/store';
	import { activeSession } from '$lib/stores/active-session';
	import { addRestoredWordsToDraft, LEAVING_MS, noteRestoreFinished, noteRestoreStarted, pageIsLeaving, sentRewindRowId } from '$lib/stores/session/restored-draft';
	import { composerBaseline, rewoundWordsKeptApart } from '$lib/stores/session/rewound-words';
	import { TRANSCRIPT_ACTIONS, type TranscriptActions } from './TranscriptHydrationBoundary.svelte';
	import { Ellipsis, Flag } from 'lucide-svelte';
	import { focusTrap } from '$lib/components/ui/focus-trap';
	import { portal } from '$lib/components/ui/portal';
	import { closeOnBack } from '$lib/navigation/close-on-back.svelte';
	import { executeRewind } from '$lib/api/client';
	import { canReportAiContent, reportAiContent } from '$lib/stores/support-report.svelte';

	interface Props {
		sessionId?: string | null;
		/** The transcript row's own id: Forward reopens the Rewind dialog only on the row it was open on. */
		rowId?: string | null;
		messageContent: string;
		messageRole: 'user' | 'assistant';
		/** 'plain' strips Markdown syntax (user prompts); 'markdown' copies the
		 *  source verbatim (assistant replies, so formatting survives a paste). */
		copyAs?: 'plain' | 'markdown';
		notSentMessageId?: string | null;
		/** Uploads the server recorded on this message (never read from its text). */
		uploadPaths?: string[];
		uploadReferences?: import('$lib/api/rewind').UploadReference[];
		messageUuid?: string | null;  // Direct UUID from JSONL - preferred for rewind
		userPromptOccurrence?: number | null;  // 0-based occurrence among identical-content user prompts — content-anchored rewind fallback when uuid is absent
		rewindEligible?: boolean;
		canRead?: boolean;
		isStreaming?: boolean;
		visible?: boolean;  // Controls button visibility without unmounting (keeps dialog alive)
		onCopy?: (content: string) => void;
		onRead?: () => void;
		isReading?: boolean;
		onRewindComplete?: (warning?: string, rewoundPrompt?: string, uploadPaths?: string[], unsentRestored?: boolean, uploadReferences?: import('$lib/api/rewind').UploadReference[]) => void;  // Optional warning for partial success + the removed user message's text (chat-input restore)
	}

	let {
		sessionId,
		rowId = null,
		messageContent,
		messageRole,
		copyAs = 'plain',
		notSentMessageId = null,
		uploadPaths = [],
		uploadReferences = [],
		messageUuid = null,  // If provided, use directly for rewind (no text matching needed)
		userPromptOccurrence = null,
		rewindEligible = true,
		canRead = false,
		isStreaming = false,
		visible = true,
		onCopy,
		onRead,
		isReading = false,
		onRewindComplete
	}: Props = $props();

	const interaction = getContext<TranscriptActions>(TRANSCRIPT_ACTIONS);
	const actionsAllowed = interaction ?? readable(true);
	const canAct = (id = sessionId) => !interaction || interaction.isCurrent(id);

	let copied = $state(false);
	let copiedTimer: ReturnType<typeof setTimeout> | null = null;
	let destroyed = false;
	onDestroy(() => { destroyed = true; if (copiedTimer) clearTimeout(copiedTimer); });
	let copyError = $state('');
	let showRewindDialog = $state(false);
	let isRewinding = $state(false);
	let loadingHistory = $state(false);
	// A restored not-sent row leaves on its own feed event; until then a second
	// click would hand the same words to the composer again.
	let restored = $state(false);
	let rewindError = $state<string | null>(null);

	const RESTORE_UNCONFIRMED = "Couldn't confirm the restore with the server, so your words were copied to the composer. The not-sent row may stay until you reload.";
	/** A failed request the server may still have carried out. A 4xx is a refusal. */
	function outcomeUnknown(error: unknown): boolean {
		const status = (error as { status?: unknown } | null)?.status;
		return typeof status !== 'number' || status === 0 || status >= 500;
	}

	/**
	 * Strip markdown syntax but keep readable text for copying
	 */
	function prepareTextForCopy(text: string): string {
		let cleaned = text;
		// Remove code block markers but keep the code content
		cleaned = cleaned.replace(/```\w*\n?/g, '');
		// Remove inline code backticks but keep content
		cleaned = cleaned.replace(/`([^`]+)`/g, '$1');
		// Remove image markdown
		cleaned = cleaned.replace(/!\[[^\]]*\]\([^)]+\)/g, '');
		// Remove link markdown but keep text
		cleaned = cleaned.replace(/\[([^\]]+)\]\([^)]+\)/g, '$1');
		// Remove bold markers (** or __) but keep text
		cleaned = cleaned.replace(/\*\*(.*?)\*\*/g, '$1');
		cleaned = cleaned.replace(/__(.*?)__/g, '$1');
		// Remove italic markers (* or _) but keep text
		cleaned = cleaned.replace(/\*(.*?)\*/g, '$1');
		cleaned = cleaned.replace(/_(.*?)_/g, '$1');
		// Remove header markers but keep text
		cleaned = cleaned.replace(/^#{1,6}\s+/gm, '');
		// Remove horizontal rules
		cleaned = cleaned.replace(/^[-*_]{3,}$/gm, '');
		// Remove numbered list markers
		cleaned = cleaned.replace(/^\d+\.\s+/gm, '');
		// Remove bullet list markers
		cleaned = cleaned.replace(/^[-*+]\s+/gm, '');
		// Remove blockquote markers
		cleaned = cleaned.replace(/^>\s*/gm, '');
		// Clean up multiple blank lines
		cleaned = cleaned.replace(/\n{3,}/g, '\n\n');
		return cleaned.trim();
	}

	async function handleCopy() {
		if (!canAct()) return;
		copied = false;
		copyError = '';
		const textToCopy = copyAs === 'markdown' ? messageContent : prepareTextForCopy(messageContent);
		if (onCopy) {
			onCopy(textToCopy);
		} else {
			try {
				await copyText(textToCopy);
				copied = true;
				if (copiedTimer) clearTimeout(copiedTimer);
				copiedTimer = setTimeout(() => {
					copied = false;
					copiedTimer = null;
				}, 2000);
			} catch (e) {
				copyError = COPY_ERROR_MESSAGE;
			}
		}
	}

	// Focus goes back to the rewind button only when the dialog was cancelled. A
	// carried-out rewind removes or moves past that row, and on a phone a focus
	// move into the transcript re-measures the composer that is taking the words
	// back, which jumps the reply above it.
	let rewindCancelled = false;

	// Each row's dialog labels itself.
	const uid = $props.id();
	const rewindTitleId = `rewind-title-${uid}`;

	function handleRewindDialogKeydown(e: KeyboardEvent) {
		// A held Enter that opened the dialog must not go on to press Rewind.
		if (e.key === 'Enter' && e.repeat) {
			e.preventDefault();
			return;
		}
		if (e.key !== 'Escape' || isRewinding) return;
		e.preventDefault();
		e.stopPropagation();
		handleRewindCancel();
	}

	function handleRewindClick(e: MouseEvent) {
		if (!sessionId || !rewindEligible || !canAct()) return;
		// Safari does not focus a clicked button; the focus trap returns focus to
		// whatever had it when the dialog opened, so make that the rewind button.
		const opener = e.currentTarget;
		if (opener instanceof HTMLElement && document.activeElement !== opener) opener.focus({ preventScroll: true });
		openRewindDialog();
	}

	function openRewindDialog(): boolean {
		if (!sessionId || !rewindEligible || !canAct()) return false;
		rewindCancelled = false;
		showRewindDialog = true;
		rewindError = null;
		if (needsWholeChat()) void activeSession.loadFullHistory();
		return true;
	}

	/**
	 * Without a uuid the prompt is found by which of the chat's identical prompts
	 * it is. A long chat opens on its newest turns and a compacted one without its
	 * early part. A count over those names an EARLIER prompt, so that path waits
	 * for the whole chat.
	 */
	function needsWholeChat(): boolean {
		const open = get(activeSession);
		return !messageUuid && !notSentMessageId && messageRole === 'user' && open.sessionId === sessionId && !!open.historyPartial;
	}

	// A row whose chat has left the screen never calls its callback: the parent
	// would hand the words to whichever composer is open now. They still have to
	// land somewhere, because the server has dropped the row. A rewind's words
	// follow the same rule here as on screen (#1083): words typed in that chat
	// since the confirm keep them apart.
	function handBackRestoredWords(
		requestedSessionId: string,
		complete: Props['onRewindComplete'],
		warning: string | undefined,
		prompt: string | undefined,
		uploads: string[] | undefined,
		composerAtConfirm: string | null = null, references: import('$lib/api/rewind').UploadReference[] = []
	) {
		if (rewoundWordsKeptApart(requestedSessionId, composerAtConfirm, prompt ?? '', uploads, undefined, references)) return;
		if (sessionId === requestedSessionId && canAct(requestedSessionId)) {
			if (references.length) complete?.(warning, prompt, uploads, true, references);
            else complete?.(warning, prompt, uploads, true);
		} else if (get(activeSession).sessionId === requestedSessionId) {
			// Back on that chat and still loading: its composer takes them once ready.
			activeSession.setPendingRestorePrompt(prompt ?? '', uploads, references);
		} else {
			addRestoredWordsToDraft(requestedSessionId, prompt ?? '', uploads, undefined, references);
			return;
		}
		// A composer takes waiting words at once. If none did, none is on screen
		// (Settings, say). Waiting words last only until the chat changes or the
		// page reloads, and the server has dropped the row, so save them.
		void tick().then(() => {
			const state = get(activeSession);
			if (state.sessionId !== requestedSessionId) return;
			if (!state.pendingRestorePrompt && !state.pendingRestoreUploadPaths?.length) return;
			activeSession.setDraft(addRestoredWordsToDraft(requestedSessionId, state.pendingRestorePrompt ?? '', state.pendingRestoreUploadPaths, state.draft, state.pendingRestoreUploadReferences));
			activeSession.clearPendingRestorePrompt();
		});
	}

	async function handleRewindConfirm() {
		// One rewind per confirm: a second press while it runs is ignored.
		if (isRewinding || loadingHistory || !sessionId || !rewindEligible || !canAct()) return;
		if (needsWholeChat()) {
			const asked = { sessionId, rowId };
			loadingHistory = true;
			rewindError = null;
			await activeSession.loadFullHistory();
			await tick(); // this row's count over the whole chat
			loadingHistory = false;
			if (destroyed || !showRewindDialog || sessionId !== asked.sessionId || !rewindEligible || !canAct()) return;
			if (needsWholeChat() || rowId !== asked.rowId) {
				rewindError = "Couldn't load the whole chat, so nothing was rewound. Try again.";
				return;
			}
		}

		// Rewind prefers the message's JSONL entry uuid — the exact, unambiguous
		// truncation target. Live v2 `message.user` events carry NO uuid, so a
		// uuid-less USER prompt falls back to content anchoring: the backend
		// resolves the checkpoint whose text equals this message (occurrence
		// disambiguates duplicates) and FAILS CLOSED when nothing matches —
		// worst case is a refusal, never a wrong truncation. Assistant messages
		// have no content affordance (resolution spans user prompts only), so a
		// missing uuid there still surfaces the refusal instead of guessing.
		const useContent = !messageUuid && messageRole === 'user' && userPromptOccurrence != null;
		if (!notSentMessageId && !messageUuid && !useContent) {
			console.error('[Rewind] Refusing to rewind: message has no JSONL uuid.', { messageRole });
			rewindError = 'Cannot rewind: this message is missing its checkpoint id. Try reloading the conversation.';
			return;
		}

		const requestedSessionId = sessionId;
		const complete = onRewindComplete;
		const removedPrompt = messageRole === 'user' ? messageContent : undefined;
		const notSentRequest = !!notSentMessageId;
		const recordedUploads = uploadPaths;
		const restoringRowId = notSentMessageId;
		// A sent prompt's words reach the browser only in this answer, while the
		// server drops the row as it handles the request. Note them first, so a
		// page that reloads before the answer still gets them back (#1083).
		const sentRowId = !notSentRequest && removedPrompt && userPromptOccurrence != null
			? sentRewindRowId(removedPrompt, userPromptOccurrence) : null;
		// The row, and this dialog with it, can leave on the feed before the
		// answer comes, which frees the composer while the words are on their way.
		// What it says now is the baseline every path compares against (#1083),
		// kept in the note too so a reload can apply the same rule.
		const composerAtConfirm = !notSentRequest && removedPrompt ? composerBaseline(requestedSessionId) : null;
		let answerLost = false;
		isRewinding = true;
		rewindError = null;
		if (restoringRowId) noteRestoreStarted(requestedSessionId, restoringRowId, removedPrompt ?? '', recordedUploads, null, uploadReferences);
		// Only the uploads the server recorded: a sent row's text can mention a
		// path that was never attached (#1084).
		if (sentRowId) noteRestoreStarted(requestedSessionId, sentRowId, removedPrompt ?? '', recordedUploads, composerAtConfirm, uploadReferences);

		try {
			// For user messages: include_response=false removes this message and everything after.
			// For assistant messages: keeps this message, removes everything after.
			const includeResponse = messageRole === 'assistant';
			const result = notSentMessageId
				? await executeRewind(requestedSessionId, '', false, 'user', null, null, notSentMessageId)
				: useContent
				? await executeRewind(requestedSessionId, '', includeResponse, 'user', userPromptOccurrence, messageContent)
				: await executeRewind(requestedSessionId, messageUuid!, includeResponse, messageRole);

			if (notSentRequest && result.unsent_restored) {
				showRewindDialog = false;
				restored = true;
				handBackRestoredWords(requestedSessionId, complete, result.warning ?? undefined, result.restored_prompt ?? removedPrompt, result.restored_upload_paths, null, result.restored_upload_references ?? uploadReferences);
				return;
			}
			// The API may finish after this row unmounts or the user changes chats.
			// Never hand an outgoing result to the incoming session's composer/store.
			// Attachments come back as chips only when the server names them, in
			// this answer or on the recorded row; mentions in the text stay text (#1084).
			const sentUploadsBack = result.restored_upload_paths?.length ? result.restored_upload_paths
				: recordedUploads.length ? recordedUploads : undefined;
            const sentReferencesBack = result.restored_upload_references ?? uploadReferences;
			if (sessionId !== requestedSessionId || !canAct(requestedSessionId)) {
				// The server dropped the row: its words go back to that chat, which
				// takes them as it finishes loading if it is open again, or keeps
				// them in its saved draft if not.
				if ((result.success || result.chat_rewound) && removedPrompt) {
					handBackRestoredWords(requestedSessionId, complete, result.warning ?? undefined, removedPrompt, sentUploadsBack, composerAtConfirm, sentReferencesBack);
				}
				return;
			}
			if (result.success || result.chat_rewound) {
				showRewindDialog = false;
				// A user-message rewind removes this very message — hand its text to
				// the parent so the composer is refilled for editing/resending.
				// Assistant-message rewinds keep their preceding prompt in the
				// transcript, so there is nothing to restore.
				// Pass warning to parent to show as system message (for partial success)
				// Words typed since the confirm are a new message: the rewound ones
				// go to the prompt stash, not into them (#1083).
				if (removedPrompt && rewoundWordsKeptApart(requestedSessionId, composerAtConfirm, removedPrompt, sentUploadsBack, undefined, sentReferencesBack)) {
					complete?.(result.warning ?? undefined);
				} else if (sentReferencesBack.length) complete?.(result.warning ?? undefined, removedPrompt, sentUploadsBack, false, sentReferencesBack);
                else if (sentUploadsBack) complete?.(result.warning ?? undefined, removedPrompt, sentUploadsBack);
				else complete?.(result.warning ?? undefined, removedPrompt);
			} else {
				rewindError = result.error || 'Rewind failed';
			}
		} catch (e) {
			// No answer means the server may have dropped the row all the same, so
			// the copy on screen is handed over. If the server did drop it, the row
			// and this note leave together; if not, the note explains why it stayed.
			if (restoringRowId && outcomeUnknown(e)) {
				answerLost = true;
				restored = true;
				const handOver = () => {
					rewindError = RESTORE_UNCONFIRMED;
					handBackRestoredWords(requestedSessionId, complete, undefined, removedPrompt, recordedUploads, null, uploadReferences);
				};
				// A reload is what cuts requests off, too, and a page that is going
				// takes its composer with it, so a page already leaving waits: only if
				// it is still alive afterwards does it hand the words over, and
				// otherwise the note is what the next page recovers them from. Words
				// handed over are saved in the draft, so their note goes with them: a
				// later reload must not hand them back a second time (#1031).
				const dropNote = () => noteRestoreFinished(requestedSessionId, restoringRowId);
				if (pageIsLeaving()) {
					setTimeout(() => { handOver(); void tick().then(dropNote); }, LEAVING_MS);
				} else {
					handOver();
					void tick().then(dropNote);
				}
				return;
			}
			// The server may have dropped the row all the same: its note stays for
			// the next page, which hands the words back only if the row is gone.
			if (sentRowId && outcomeUnknown(e)) answerLost = true;
			if (sessionId !== requestedSessionId || !canAct(requestedSessionId)) return;
			console.error('Rewind error:', e);
			rewindError = e instanceof Error ? e.message : 'Unknown error';
		} finally {
			isRewinding = false;
			if (restoringRowId && !answerLost) noteRestoreFinished(requestedSessionId, restoringRowId);
			if (sentRowId && !answerLost) noteRestoreFinished(requestedSessionId, sentRowId);
		}
	}

	function handleRewindCancel() {
		// Like Cancel, the backdrop cannot dismiss a rewind already asked for.
		if (isRewinding) return;
		rewindCancelled = true;
		showRewindDialog = false;
		rewindError = null;
	}
	// Browser Back cancels the dialog and stays in the chat, like the other
	// overlays; Forward shows it again while this row can still rewind.
	closeOnBack('rewindDialog', {
		key: () => (rowId ? `${sessionId}|${rowId}` : null),
		isOpen: () => showRewindDialog && $actionsAllowed,
		close: handleRewindCancel,
		reopen: openRewindDialog
	});

	// Truncate message for preview
	function getMessagePreview(content: string, maxLength: number = 100): string {
		const cleaned = prepareTextForCopy(content);
		if (cleaned.length <= maxLength) return cleaned;
		return cleaned.substring(0, maxLength) + '...';
	}

	/* ---------- ⋯ overflow menu (Android app only: Report message) ---------- */

	const showOverflow = $derived(messageRole === 'assistant' && !isStreaming && canReportAiContent());

	let menuOpen = $state(false);
	let menuTrigger = $state<HTMLButtonElement | null>(null);
	let menuEl = $state<HTMLDivElement | null>(null);
	let menuPos = $state<{ top: number; left: number; above: boolean }>({ top: 0, left: 0, above: false });
	const MENU_GAP = 6;
	const VIEWPORT_MARGIN = 8;

	/** Anchor the menu to the ⋯: right edges aligned, below unless there is no room. */
	function placeMenu() {
		if (!menuTrigger || !menuEl) return;
		const anchor = menuTrigger.getBoundingClientRect();
		const width = menuEl.offsetWidth;
		const height = menuEl.offsetHeight;
		const viewH = window.visualViewport?.height ?? window.innerHeight;
		const viewW = window.innerWidth;
		const above = anchor.bottom + MENU_GAP + height > viewH - VIEWPORT_MARGIN && anchor.top - MENU_GAP - height >= VIEWPORT_MARGIN;
		const top = above ? anchor.top - MENU_GAP - height : anchor.bottom + MENU_GAP;
		const left = Math.min(Math.max(anchor.right - width, VIEWPORT_MARGIN), viewW - width - VIEWPORT_MARGIN);
		menuPos = { top, left, above };
	}

	function menuItems(): HTMLElement[] {
		return Array.from(menuEl?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);
	}

	async function openMenu() {
		if (!canAct()) return;
		menuOpen = true;
		await tick();
		if (!canAct()) return;
		placeMenu();
		menuItems()[0]?.focus({ preventScroll: true });
	}

	function closeMenu(restoreFocus = false) {
		if (!menuOpen) return;
		menuOpen = false;
		if (restoreFocus) menuTrigger?.focus({ preventScroll: true });
	}

	function toggleMenu() {
		if (menuOpen) closeMenu();
		else void openMenu();
	}

	function onMenuKeydown(event: KeyboardEvent) {
		const items = menuItems();
		const at = items.indexOf(document.activeElement as HTMLElement);
		if (event.key === 'Escape') {
			event.preventDefault();
			closeMenu(true);
		} else if (event.key === 'Tab') {
			closeMenu();
		} else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
			event.preventDefault();
			const step = event.key === 'ArrowDown' ? 1 : -1;
			items[(at + step + items.length) % items.length]?.focus();
		} else if (event.key === 'Home' || event.key === 'End') {
			event.preventDefault();
			items[event.key === 'Home' ? 0 : items.length - 1]?.focus();
		}
	}

	function handleReport() {
		if (!canAct()) return;
		closeMenu();
		reportAiContent(messageContent, sessionId);
	}

	// While open: a press outside, a scroll or a resize closes the menu (it is
	// fixed to where the ⋯ was, so it must not float away from it).
	$effect(() => {
		if (!menuOpen) return;
		const onPointer = (event: PointerEvent) => {
			const target = event.target as Node | null;
			if (target && (menuEl?.contains(target) || menuTrigger?.contains(target))) return;
			closeMenu();
		};
		const onMove = (event: Event) => {
			if (event.type === 'scroll' && menuEl?.contains(event.target as Node)) return;
			closeMenu();
		};
		document.addEventListener('pointerdown', onPointer, true);
		window.addEventListener('scroll', onMove, true);
		window.addEventListener('resize', onMove);
		return () => {
			document.removeEventListener('pointerdown', onPointer, true);
			window.removeEventListener('scroll', onMove, true);
			window.removeEventListener('resize', onMove);
		};
	});

	// The entry can disappear under an open menu (a new turn starts streaming).
	$effect(() => {
		if (!$actionsAllowed) {
			showRewindDialog = false;
			rewindError = null;
		}
		if (!showOverflow || !visible || !$actionsAllowed) menuOpen = false;
	});
</script>

<!-- Action buttons - visibility controlled by prop, component stays mounted for dialog -->
{#if visible}
<div class="message-actions flex items-center gap-1">
	{#if copyError}<span role="alert" class="text-xs text-destructive">{copyError}</span>{/if}
	<!-- Copy button -->
	<button
		type="button"
		class="action-btn"
		onclick={handleCopy}
		title="Copy"
		aria-label={copied ? 'Copied' : 'Copy message'}
	>
		{#if copied}
			<svg class="w-3.5 h-3.5 text-green-500" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
				<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
			</svg>
		{:else}
			<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
				<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
			</svg>
		{/if}
	</button>
	<span class="sr-only" aria-live="polite">{copied ? 'Copied to clipboard' : ''}</span>

	<!-- Read button (assistant only) -->
	{#if canRead && !isStreaming}
		<button
			class="action-btn"
			onclick={onRead}
			title={isReading ? "Stop reading" : "Read aloud"}
		>
			{#if isReading}
				<svg class="w-3.5 h-3.5 text-orange-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 10a1 1 0 011-1h4a1 1 0 011 1v4a1 1 0 01-1 1h-4a1 1 0 01-1-1v-4z" />
				</svg>
			{:else}
				<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15.536 8.464a5 5 0 010 7.072m2.828-9.9a9 9 0 010 12.728M5.586 15H4a1 1 0 01-1-1v-4a1 1 0 011-1h1.586l4.707-4.707C10.923 3.663 12 4.109 12 5v14c0 .891-1.077 1.337-1.707.707L5.586 15z" />
				</svg>
			{/if}
		</button>
	{/if}

	<!-- ⋯ overflow (assistant, Android app only): holds Report message for
	     Google Play's generative-AI policy. Absent on web, desktop and Docker. -->
	{#if showOverflow}
		<button
			type="button"
			class="action-btn"
			class:menu-open={menuOpen}
			bind:this={menuTrigger}
			onclick={toggleMenu}
			title="More actions"
			aria-label="More actions"
			aria-haspopup="menu"
			aria-expanded={menuOpen}
			data-testid="message-overflow"
		>
			<Ellipsis class="w-3.5 h-3.5" strokeWidth={2} aria-hidden="true" />
		</button>
	{/if}

	<!-- A not-sent row returns its words to the composer. Nothing is removed from
	     sent history or sent automatically, so it needs no confirmation. -->
	{#if notSentMessageId}
		{#if sessionId && !isStreaming}
			<button
				type="button"
				class="restore-btn"
				onclick={handleRewindConfirm}
				disabled={isRewinding || restored}
			>
				{isRewinding ? 'Restoring…' : restored ? 'Restored' : 'Restore to composer'}
			</button>
			{#if rewindError}<span class="restore-error" role="alert">{rewindError}</span>{/if}
		{/if}
	<!-- Rewind button - only available for user messages -->
	{:else if sessionId && !isStreaming && messageRole === 'user'}
		<button
			class="action-btn disabled:opacity-40 disabled:cursor-not-allowed"
			onclick={handleRewindClick}
			disabled={!rewindEligible}
			title={rewindEligible ? "Rewind to before this message" : "Mid-turn messages have no independent rewind checkpoint"}
		>
			<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
				<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12.066 11.2a1 1 0 000 1.6l5.334 4A1 1 0 0019 16V8a1 1 0 00-1.6-.8l-5.333 4zM4.066 11.2a1 1 0 000 1.6l5.334 4A1 1 0 0011 16V8a1 1 0 00-1.6-.8l-5.334 4z" />
			</svg>
		</button>
	{/if}
</div>
{/if}

<!-- ⋯ menu - portaled to body: the message container clips overflow -->
{#if menuOpen && showOverflow && $actionsAllowed}
	<!-- svelte-ignore a11y_interactive_supports_focus -->
	<div
		use:portal
		bind:this={menuEl}
		class="msg-menu"
		class:above={menuPos.above}
		style:top="{menuPos.top}px"
		style:left="{menuPos.left}px"
		role="menu"
		aria-label="Message actions"
		onkeydown={onMenuKeydown}
	>
		<button type="button" class="msg-menu-item" role="menuitem" tabindex="-1" onclick={handleReport}>
			<Flag class="msg-menu-icon" size={15} strokeWidth={1.8} aria-hidden="true" />
			<span>Report message</span>
		</button>
	</div>
{/if}

<!-- Rewind confirmation, portaled to <body> to escape the row's content-visibility
     containment. The focus trap moves focus to Rewind, keeps Tab inside and, when
     cancelled, returns focus to the rewind button. (Inline rather than
     ui/ConfirmDialog: with that component a phone rewind of the latest turn paints
     one frame of the kept reply out of place; see the rewind-transcript journey.) -->
{#if showRewindDialog && $actionsAllowed}
	<div
		use:portal
		use:focusTrap={{ initial: '[data-rewind-confirm]', returnFocus: () => rewindCancelled }}
		class="fixed inset-0 z-50 flex items-center justify-center"
		role="dialog"
		aria-modal="true"
		aria-labelledby={rewindTitleId}
		tabindex="-1"
		onkeydown={handleRewindDialogKeydown}
	>
		<button class="absolute inset-0 w-full h-full bg-black/50 border-none p-0 cursor-default" onclick={handleRewindCancel} tabindex="-1" aria-label="Cancel"></button>
		<div class="relative bg-card border border-border rounded-lg shadow-lg max-w-md w-full mx-4 p-4">
			<h3 id={rewindTitleId} class="text-lg font-semibold text-foreground mb-2">Rewind conversation?</h3>

			<p class="text-sm text-muted-foreground mb-3">
				{#if messageRole === 'user'}
					This will remove this message and all messages after it. Cannot be undone.
				{:else}
					This will keep this response and remove all messages after it. Cannot be undone.
				{/if}
			</p>

			<div class="bg-muted/50 rounded-sm p-2 mb-4 text-sm text-foreground">
				<span class="text-muted-foreground font-medium">
					{messageRole === 'user' ? 'You:' : 'Assistant:'}
				</span>
				<span class="ml-1">{getMessagePreview(messageContent)}</span>
			</div>

			{#if rewindError}
				<div class="bg-destructive/10 border border-destructive/30 text-destructive text-sm px-3 py-2 rounded-sm mb-4" role="alert">
					{rewindError}
				</div>
			{/if}

			<!-- While the rewind runs both actions do nothing (their handlers check
			     isRewinding) but stay focusable: a disabled button would drop focus
			     out of the dialog, beyond the trap and Escape. -->
			<div class="flex justify-end gap-2">
				<button
					class="px-3 py-1.5 text-sm rounded-sm border border-border msg-action-btn transition-colors aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
					onclick={handleRewindCancel}
					aria-disabled={isRewinding || undefined}
				>
					Cancel
				</button>
				<button
					data-rewind-confirm
					class="px-3 py-1.5 text-sm rounded-sm bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
					onclick={handleRewindConfirm}
					aria-disabled={isRewinding || loadingHistory || undefined}
				>
					{isRewinding ? 'Rewinding…' : loadingHistory ? 'Loading chat…' : 'Rewind'}
				</button>
			</div>
		</div>
	</div>
{/if}

<style>
	.restore-btn {
		padding: 0.125rem 0.5rem;
		min-height: 1.75rem;
		border: 1px solid var(--border);
		border-radius: 0.375rem;
		background: transparent;
		color: var(--foreground);
		font-size: 0.75rem;
		white-space: nowrap;
	}

	.restore-btn:hover:not(:disabled) { background: var(--accent); }
	.restore-btn:disabled { opacity: 0.6; cursor: default; }

	@media (max-width: 639px) {
		.restore-btn { min-height: 2.75rem; padding-inline: 0.75rem; }
	}

	.restore-error {
		color: var(--destructive);
		font-size: 0.75rem;
	}

	.action-btn {
		display: flex;
		align-items: center;
		justify-content: center;
		padding: 0.25rem;
		border-radius: 0.25rem;
		color: var(--muted-foreground);
		transition: all 0.15s ease;
	}

	.action-btn:hover {
		background-color: var(--muted);
		color: var(--foreground);
	}

	.action-btn:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
		color: var(--foreground);
	}

	.action-btn:active {
		background-color: var(--muted);
		transform: scale(0.94);
	}

	/* The ⋯ reads as pressed while its menu is open. */
	.action-btn.menu-open {
		background-color: var(--muted);
		color: var(--foreground);
	}

	/* ⋯ menu: the same card, border, radius and shadow as the session title
	   menu, fixed to the ⋯ so it escapes the message's clipping. */
	.msg-menu {
		position: fixed;
		z-index: 60;
		min-width: 176px;
		max-width: calc(100vw - 16px);
		padding: 4px;
		background: var(--card);
		border: 1px solid var(--menu-border);
		border-radius: var(--menu-radius);
		box-shadow: var(--menu-shadow);
		transform-origin: top right;
		animation: msg-menu-in 140ms cubic-bezier(0.16, 1, 0.3, 1);
	}
	.msg-menu.above {
		transform-origin: bottom right;
		animation-name: msg-menu-in-above;
	}

	@keyframes msg-menu-in {
		from { opacity: 0; transform: translateY(-4px) scale(0.97); }
		to { opacity: 1; transform: none; }
	}
	@keyframes msg-menu-in-above {
		from { opacity: 0; transform: translateY(4px) scale(0.97); }
		to { opacity: 1; transform: none; }
	}

	.msg-menu-item {
		display: flex;
		align-items: center;
		gap: 10px;
		width: 100%;
		min-height: var(--menu-row);
		padding: 7px 12px 7px 10px;
		background: transparent;
		border: none;
		border-radius: var(--menu-row-radius);
		color: var(--foreground);
		font: inherit;
		font-size: 13px;
		text-align: left;
		cursor: pointer;
		transition: background-color 120ms ease, color 120ms ease;
	}
	.msg-menu-item :global(.msg-menu-icon) {
		flex-shrink: 0;
		color: var(--muted-foreground);
		transition: color 120ms ease;
	}
	.msg-menu-item:hover,
	.msg-menu-item:focus-visible {
		background: var(--hover-overlay);
	}
	.msg-menu-item:hover :global(.msg-menu-icon),
	.msg-menu-item:focus-visible :global(.msg-menu-icon) {
		color: var(--destructive);
	}
	.msg-menu-item:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}
	.msg-menu-item:active {
		background: color-mix(in oklch, var(--destructive) 12%, transparent);
	}

	.msg-action-btn:hover {
		background: var(--hover-overlay);
	}

	.msg-action-btn:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}

	/* Touch: a 32px visual button with an invisible 44px hit area, so the
	   footer row keeps its height while the target meets touch guidelines.
	   This covers narrow web windows; the phone app's shell applies the same
	   rules at every width from mobile/src/mobile.css. */
	@media (max-width: 639px) {
		/* 32px buttons on a 44px pitch, so neighbouring targets never overlap. */
		.message-actions {
			gap: 12px;
		}

		.action-btn {
			position: relative;
			width: 32px;
			height: 32px;
			padding: 0;
		}

		.action-btn::after {
			content: '';
			position: absolute;
			inset: -6px;
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.action-btn { transition: none; }
		.action-btn:active { transform: none; }
		.msg-menu { animation: none; }
		.msg-menu-item,
		.msg-menu-item :global(.msg-menu-icon) { transition: none; }
	}
</style>
